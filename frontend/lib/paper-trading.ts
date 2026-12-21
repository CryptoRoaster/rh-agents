// Paper trading of the stream paper pilots: the read-only API's shapes and pure
// helpers. Every figure is a virtual book's (HYPOTHETICAL_NOT_EXECUTABLE): no
// order, no fill on any chain, no wallet. Nothing here can start or change a run.
import { untrustedText } from "./solana";

export const RULES = [
  "AGENTS",
  "FLOW_MOMENTUM",
  "FIRST_SECURE_INSTANT",
] as const;
export type Rule = (typeof RULES)[number];

export const PILOT_ID = /^stream-paper-pilot-[0-9]{2,3}$/;
export const PILOT_PARAM = "pilot";

export type Phase =
  "COMPLETED" | "RUNNING" | "STALE" | "FAILED" | "PREPARED" | "UNKNOWN";

export interface BookSummary {
  rule: Rule;
  available: boolean;
  entries: number | null;
  closed_trades: number | null;
  unresolved_positions: number | null;
  pnl_after_all_costs_lamports: number | null;
}

export interface PilotSummary {
  id: string;
  number: number;
  approval_id: string;
  phase: Phase;
  approval: string;
  started_at: string | null;
  ended_at: string | null;
  stream_end: string | null;
  evaluated: boolean;
  books: BookSummary[];
  warnings: string[];
  last_data_at: string | null;
}

export interface PaperCatalog {
  view: string;
  root_found: boolean;
  pilots: PilotSummary[];
  default_pilot: string | null;
  latest_completed: string | null;
  running: string[];
  open_approvals: string[];
  label: string;
  claim: string;
  trade_release: "NOT_GRANTED";
  read_at: string;
  scope: string;
}

export interface Costs {
  curve_fees_and_impact: number;
  haircut_network_and_rent: number;
}

export interface PositionCosts {
  curve_fees_and_impact_lamports: number;
  haircut_network_and_rent_lamports: number;
  total_lamports: number;
  haircut_lamports?: number;
  network_fees_lamports?: number;
  rent_lamports?: number;
}

export interface Position {
  rule: Rule;
  follow: number | null;
  mint: string | null;
  status: "CLOSED" | "UNRESOLVED" | "OPEN";
  entry: {
    decision_at: string | null;
    fill_at: string | null;
    mid_lamports_per_raw_token: string | null;
    lamports_in: number;
    tokens_minimum: number | null;
  };
  agents_at_entry: {
    vector: string | null;
    pulse: string | null;
    commander_operational: string | null;
    commander_paper: string | null;
    failed: string[];
  } | null;
  sentinel_at_entry: string[] | null;
  security: { verified_at_entry: boolean; conditions: string[] };
  exit: {
    reason: string | null;
    decision_at: string | null;
    fill_at: string | null;
    mid_lamports_per_raw_token: string | null;
    return_mid: string | null;
    hold_seconds: number | null;
    exit_real_sol_lamports: number | null;
    sell_expected_lamports: number | null;
    sell_minimum_lamports: number | null;
  } | null;
  result: {
    pnl_before_costs_lamports: number;
    pnl_after_curve_fees_lamports: number;
    pnl_after_all_costs_lamports: number;
  } | null;
  costs: PositionCosts | null;
  unresolved?: {
    reason: string;
    last_quoted_state_at: string | null;
    note: string;
  };
}

export interface EquityPoint {
  at: string | null;
  lamports: number;
  event: "START" | "EXIT" | "END";
  follow: number | null;
}

export interface Equity {
  basis: "REALIZED";
  points: EquityPoint[];
  unresolved_from: string | null;
  complete: boolean;
}

export interface MissingBook {
  rule: Rule;
  available: false;
  reason: string;
}

export interface Book {
  rule: Rule;
  available: true;
  rule_text: string | null;
  capital_lamports: number | null;
  portfolio_value_lamports: number | null;
  portfolio_basis: string;
  virtual_cash_end_lamports: number | null;
  realized_pnl_lamports: number | null;
  unrealized_pnl_lamports: number | null;
  unrealized_basis: string;
  pnl_before_costs_lamports: number | null;
  pnl_after_curve_fees_lamports: number | null;
  pnl_after_all_costs_lamports: number | null;
  costs_lamports: Costs | null;
  entries: number;
  closed_trades: number;
  unresolved_positions: number;
  // while a run lasts: positions on a curve still followed (exit pending)
  open_positions?: number;
  wins: number | null;
  losses: number | null;
  hit_rate: string | null;
  max_drawdown_lamports: number | null;
  hold_seconds: { min: number; max: number } | null;
  mean_hold_seconds: number | null;
  best_trade_lamports: number | null;
  worst_trade_lamports: number | null;
  entry_refusals: Record<string, number>;
  decisions: number | null;
  positions: Position[] | null;
  positions_reason: string | null;
  equity: Equity;
  sample: { closed_trades: number; sufficient: boolean; note: string };
}

export type AnyBook = Book | MissingBook;

export interface Limited {
  used: number | null;
  limit: number | null;
}

export interface Activity {
  discovery: Record<string, number>;
  selection: {
    pool: number | null;
    by_origin: Record<string, number> | null;
    screens: number | null;
    holder_reads: number | null;
    states: Record<string, number> | null;
  } | null;
  candidates: {
    pool: number | null;
    screened_curves: number;
    passed_screen: number;
    follows: number;
    eligible_instants: number;
    holder_reads: number | null;
    screens: number | null;
    last_refusal_per_curve: Record<string, number>;
    left_pool: Record<string, number>;
    final_states: Record<string, number> | null;
  } | null;
  chosen: {
    mint: string | null;
    origin: string | null;
    state: string | null;
    detected_at: string | null;
    screened_at: string | null;
    screen: string | null;
    real_sol_lamports: number | null;
    inflow_lamports: number | null;
    inflow_sol_per_minute: string | null;
    top10_share_excl_curve: string | null;
  }[];
  follows: {
    number: number | null;
    mint: string | null;
    trades: number | null;
    coverage: string | null;
    join: string | null;
    mayhem: boolean | null;
    release_reason: string | null;
  }[];
  eligible_instants: number | null;
  decisions: number | null;
  security: {
    instants: Record<string, number>;
    required_evidence_missing: Record<string, number>;
    optional_analysis_missing: Record<string, number>;
  } | null;
  agents: {
    usable: Record<string, number> | null;
    verdicts: Record<string, Record<string, number>> | null;
    commander: Record<string, number> | null;
    sentinel: Record<string, number> | null;
    pulse_triggers: number | null;
    vector_setups: number | null;
    executions_forwarded: number | null;
  } | null;
  resources: {
    reserved_credits: Limited;
    http_reads: Limited;
    messages: Limited;
    bytes: Limited;
    subscriptions: Limited;
    estimated_credits: number | null;
    estimate_label: string | null;
    trades_received: number | null;
    run_seconds: number | null;
  };
}

export interface PilotStatus {
  phase: Phase;
  approval_id: string | null;
  approval: string;
  approval_state_after: string | null;
  exit_code: string | null;
  started_at: string | null;
  ended_at: string | null;
  duration_seconds: number | null;
  planned_end_at: string | null;
  stream_end: string | null;
  stop_reason: string | null;
  halted: boolean | null;
  watchdog: { event: string; at: string | null } | null;
  progress: {
    elapsed_seconds: number;
    planned_seconds: number;
    remaining_seconds: number;
    fraction: number | null;
    observation_end_at: string | null;
    watchdog_kill_at: string | null;
    basis: string;
  } | null;
}

export interface PilotView {
  id: string;
  number: number;
  approval_id: string;
  run_id: string | null;
  code_sha: string | null;
  plan_digest: string | null;
  study: {
    interim?: boolean;
    name: string | null;
    version: string | null;
    written_at: string | null;
    claim: string | null;
    trade_release: string | null;
  } | null;
  replay: { equivalent?: boolean } | null;
  recompute: {
    status:
      | "MATCH"
      | "MISMATCH"
      | "NOT_NEEDED"
      | "NOT_APPLICABLE"
      | "UNAVAILABLE"
      | "LIVE";
    reason?: string;
    differs?: Record<string, string[]>;
  };
  files: Record<string, string>;
  last_data_at: string | null;
  terms: {
    virtual_capital_lamports: number | null;
    entry_lamports: number | null;
    take_profit: string | null;
    stop_loss: string | null;
    max_hold_seconds: number | null;
    haircut_bps: number | null;
    network_fee_lamports_per_side: number | null;
    token_account_rent_lamports: number | null;
    rules: string | null;
  };
  books: AnyBook[];
  activity: Activity | null;
  no_trade_causes: { code: string; detail: unknown }[];
  warnings: string[];
  status: PilotStatus;
  label: string;
  claim: string;
  trade_release: "NOT_GRANTED";
  read_at: string;
  // A running pilot's local interim state (null when the run has ended).
  live?: LiveState | null;
  // The operational dashboard's reading of the same pilot.
  agents?: AgentsView;
  network?: NetworkView;
  timeline?: Timeline;
}

export interface LiveState {
  phase: "RUNNING" | "ENDED" | null;
  as_of: string | null;
  written_at: string | null;
  interval_seconds: number | null;
  rows: number | null;
  flushes: number | null;
  journal_dropped: number | null;
  feed_started_at: string | null;
  feed_run_seconds: number | null;
  problem: string | null;
  provisional: true;
  final_only: string[];
  counters?: "AS_WRITTEN_BY_THE_RUNNER" | "NOT_RECORDED_BEFORE_THE_END";
  age_seconds?: number | null;
  stale?: boolean;
  stale_after_seconds?: number;
}

export interface RoleView {
  name: string;
  task: string;
  kind: "specialist" | "control" | "service";
  state:
    "EVALUATED" | "INTERIM" | "NO_DECISION_INSTANT" | "NOT_PRESENT" | "NO_DATA";
  decisions?: number;
  usable?: number | null;
  verdicts?: [string, number][];
  judgements?: [string, number][];
  abstentions?: [string, number][];
  evidence_gaps?: [string, number][];
  latest?: {
    at: string | null;
    judgement: string | null;
    basis: string | null;
    evidence_available: string[];
    evidence_missing: string[];
  } | null;
  last_instant_at?: string | null;
  last_finding?: string | null;
  blocked_entries?: number;
  blocking?: [string, number][];
}

export interface AgentsView {
  state: "EVALUATED" | "INTERIM" | "NOT_EVALUATED";
  instants?: number;
  ledger_entries?: number | null;
  pulse_triggers?: number | null;
  vector_setups?: number | null;
  note: string;
  roles: RoleView[];
}

export interface NetworkView {
  edges: { from: string; to: string; instants: number }[];
  note: string;
  active?: boolean;
}

export interface TimelineEvent {
  at: string;
  kind: string;
  actor: string;
  code: string;
  tone: "info" | "success" | "warning" | "danger";
  mint?: string | null;
  rule?: string | null;
  follow?: number | null;
  candidates?: number | null;
  passed?: number | null;
  chosen?: string | null;
  refusals?: [string, number][];
  top10_share?: string | null;
  failed?: string[];
  commander?: string | null;
  lamports?: number | null;
  net_lamports?: number | null;
}

export interface Timeline {
  events: TimelineEvent[];
  total: number;
  truncated: boolean;
  discoveries_shown: number;
  counts: Record<string, number>;
  sources: Record<string, string>;
  first_at: string | null;
  last_at: string | null;
}

// --- paths ------------------------------------------------------------------

export function pilotPath(id: string | null): string | null {
  return id !== null && PILOT_ID.test(id) ? `paper-trading/${id}` : null;
}

export function chosenPilot(
  requested: string | null,
  catalog: PaperCatalog | null,
): string | null {
  if (!catalog) return null;
  if (requested && catalog.pilots.some((p) => p.id === requested))
    return requested;
  return catalog.default_pilot;
}

// --- numbers ------------------------------------------------------------------

const LAMPORTS = 1_000_000_000;
const SOL = new Intl.NumberFormat("de-DE", {
  minimumFractionDigits: 4,
  maximumFractionDigits: 4,
});
const PRICE = new Intl.NumberFormat("de-DE", { maximumSignificantDigits: 4 });
const SHARE = new Intl.NumberFormat("de-DE", {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

// Lamports as SOL, four decimals; a missing value is said, never a zero.
export function sol(
  lamports: number | null | undefined,
  { sign = false }: { sign?: boolean } = {},
): string {
  if (lamports === null || lamports === undefined || !Number.isFinite(lamports))
    return "nicht belegt";
  const text = SOL.format(lamports / LAMPORTS);
  const plus = sign && lamports > 0 ? "+" : "";
  return `${plus}${text} SOL`;
}

export function solNumber(lamports: number): number {
  return lamports / LAMPORTS;
}

// A ratio given as a decimal string ("0.3068") in per cent.
export function ratio(
  value: string | null | undefined,
  { sign = false }: { sign?: boolean } = {},
): string {
  if (value === null || value === undefined) return "nicht belegt";
  const number = Number(value);
  if (!Number.isFinite(number)) return "nicht belegt";
  const plus = sign && number > 0 ? "+" : "";
  return `${plus}${SHARE.format(number * 100)} %`;
}

// The curve's marginal price: lamports per raw token unit, as recorded.
export function midPrice(value: string | null | undefined): string {
  if (value === null || value === undefined) return "nicht belegt";
  const number = Number(value);
  return Number.isFinite(number) ? PRICE.format(number) : "nicht belegt";
}

export function shortMint(value: string | null | undefined): string {
  if (!value) return "unbekannt";
  const text = untrustedText(value, 64);
  return text.length > 12 ? `${text.slice(0, 4)}…${text.slice(-4)}` : text;
}

// A holding time exact to the second (150 s is "2 min 30 s", never "3 min").
export function hold(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds))
    return "nicht belegt";
  const whole = Math.round(seconds);
  if (whole < 60) return `${whole} s`;
  const minutes = Math.floor(whole / 60);
  const rest = whole % 60;
  return rest ? `${minutes} min ${rest} s` : `${minutes} min`;
}

export function tone(lamports: number | null | undefined): string | undefined {
  if (lamports === null || lamports === undefined || lamports === 0)
    return undefined;
  return lamports > 0 ? "up" : "down";
}

// --- words ------------------------------------------------------------------

export const RULE_TITLE: Record<Rule, string> = {
  AGENTS: "AGENTS",
  FLOW_MOMENTUM: "FLOW_MOMENTUM",
  FIRST_SECURE_INSTANT: "FIRST_SECURE_INSTANT",
};

export const RULE_HINT: Record<Rule, string> = {
  AGENTS:
    "Agenten-Buch: VECTOR-Setup an einem früheren Zeitpunkt, PULSE löst jetzt aus; FUSE nicht negativ, COMMANDER lehnt nicht ab.",
  FLOW_MOMENTUM:
    "Vergleichsregel: ORBIT-Flussbänder jetzt positiv (Netto-Zufluss, Kaufdruck, Kurs steigt); kein Agenten-Setup nötig.",
  FIRST_SECURE_INSTANT:
    "Naive Basislinie: erster Zeitpunkt einer Verfolgung, an dem die Sicherheit hält; kein Marktsignal.",
};

const PHASE_TEXT: Record<Phase, string> = {
  COMPLETED: "Beendet",
  RUNNING: "Läuft",
  STALE: "Unklar – kein Abschluss aufgezeichnet",
  FAILED: "Abgebrochen",
  PREPARED: "Vorbereitet, nicht gestartet",
  UNKNOWN: "Unbekannt",
};

export function phaseText(phase: Phase): string {
  return PHASE_TEXT[phase] ?? phase;
}

const APPROVAL_TEXT: Record<string, string> = {
  RETIRED: "Freigabe verbraucht und im Code zurückgezogen",
  OPEN: "Freigabe offen",
  NOT_OPEN: "Keine offene Freigabe",
  SERIES_WINDOW: "Fenster der Serienfreigabe (einmalig)",
  UNKNOWN: "Freigabe unbekannt",
};

export function approvalText(code: string): string {
  return APPROVAL_TEXT[code] ?? code;
}

const WORDS: Record<string, string> = {
  // stream ends
  RUN_TIME_REACHED: "Laufzeit erreicht",
  MESSAGE_CAP: "Nachrichtenlimit erreicht",
  SELECTION_EXHAUSTED: "Auswahl erschöpft",
  TEST_END: "Testende",
  // exits
  TAKE_PROFIT: "Gewinnziel erreicht (Take Profit)",
  STOP_LOSS: "Verlustgrenze erreicht (Stop Loss)",
  SETUP_INVALIDATED: "Setup ungültig geworden",
  MAX_HOLD: "Maximale Haltedauer erreicht",
  FOLLOW_END: "Verfolgung beendet",
  UNEVIDENCED_NO_PROVEN_EXIT_STATE:
    "Kein belegter Exit: kein bewiesener, quotierbarer Kurvenzustand nach dem Einstieg",
  NO_EXIT_RECORDED: "Kein Exit aufgezeichnet",
  // portfolio bases
  CAPITAL_PLUS_REALIZED_ALL_CLOSED:
    "Startkapital plus realisiertes Ergebnis; alle Positionen geschlossen",
  NOT_PROVABLE_OPEN_POSITION_WITHOUT_EXIT:
    "Nicht belegbar: offene Position ohne belegten Exit",
  UNKNOWN: "Unbekannt",
  NOT_PROVABLE: "Nicht belegbar",
  NO_OPEN_POSITION: "Keine offene Position",
  // book availability
  NOT_IN_STUDY: "Nicht Teil dieser Auswertung (ältere Studienversion)",
  NOT_EVALUATED: "Lauf nicht ausgewertet",
  READ_AGAIN_DIFFERS_FROM_STUDY:
    "Einzelpositionen zurückgehalten: Nachrechnung weicht von der Studie ab",
  // no-trade causes
  NO_CURVE_FOLLOWED: "Keine Kurve verfolgt",
  FOLLOW_NOT_FULLY_PROVEN: "Verfolgung nicht lückenlos belegt",
  NO_ELIGIBLE_DECISION_INSTANT: "Kein zulässiger Entscheidungszeitpunkt",
  ENTRY_CONDITIONS_NOT_MET: "Einstiegsbedingungen nie alle erfüllt",
  RUN_RESULT_MISSING: "Kein Laufergebnis vorhanden",
  // warnings
  BOOKS_READ_AGAIN_DIFFER_FROM_STUDY:
    "Nachrechnung der Bücher weicht von der gespeicherten Studie ab",
  BOOKS_NOT_READ_AGAIN: "Bücher konnten nicht nachgerechnet werden",
  REPLAY_NOT_EQUIVALENT: "Replay-Prüfung nicht gleichwertig",
  REPLAY_NOT_CHECKED: "Replay-Prüfung fehlt",
  RUN_NOT_EVALUATED: "Lauf ohne Auswertung (keine Studie)",
  RUN_STATE_STALE_NO_END_RECORDED:
    "Veraltet: Lauf über seine Frist hinaus ohne aufgezeichnetes Ende",
  STUDY_NAMED_BY_EVAL_OUT_MISSING: "Genannte Studie fehlt",
  SEVERAL_STUDIES_NONE_CHOSEN: "Mehrere Studien, keine eindeutig",
  // entry conditions
  AGENT_INSTANT_ELIGIBLE: "Agenten-Zeitpunkt zulässig",
  PULSE_TRIGGERED_ON_EARLIER_VECTOR_SETUP:
    "PULSE löst auf früherem VECTOR-Setup aus",
  SECURITY_VERIFIED: "Sicherheit verifiziert",
  HOLDER_CONCENTRATION_WITHIN_LIMIT: "Holder-Konzentration im Limit",
  FUSE_NOT_ADVERSE: "FUSE nicht negativ",
  COMMANDER_NOT_REJECTING: "COMMANDER lehnt nicht ab",
  STANDARD_CURVE: "Standard-Kurve (kein Mayhem)",
  LIQUIDITY_SUFFICIENT: "Liquidität ausreichend",
  FILL_STATE_PROVEN_AND_QUOTED: "Fill-Zustand bewiesen und quotiert",
  PAPER_LIMITS: "Paper-Limits (eine Position, Einstiege, Verlustgrenze)",
  "MOMENTUM:FLOW_NET_FLOW_POSITIVE": "Netto-Zufluss positiv",
  "MOMENTUM:FLOW_BUY_PRESSURE_POSITIVE": "Kaufdruck positiv",
  "MOMENTUM:FLOW_PRICE_MOVE_UP": "Kurs steigt",
  // selection
  FOLLOWED: "Verfolgt",
  POOLED: "Im Pool, nicht gewählt",
  "REJECTED:ILLIQUID": "Abgelehnt: illiquide",
  "REJECTED:MAYHEM_CURVE": "Abgelehnt: Mayhem-Kurve",
  "REJECTED:NON_SOL_QUOTE": "Abgelehnt: Quote nicht in SOL",
  "REJECTED:INACTIVE": "Abgelehnt: inaktiv",
  "REJECTED:HISTORY_BELOW_LIQUIDITY": "Abgelehnt: Historie unter Liquidität",
  "REJECTED:HOLDER_CONCENTRATION_ABOVE_LIMIT":
    "Abgelehnt: Holder-Konzentration über Limit",
  LIQUIDITY_BELOW_MIN: "Liquidität unter Minimum",
  MAYHEM_CURVE: "Mayhem-Kurve",
  AGE_BELOW_FLOOR: "Zu jung",
  NET_INFLOW_BELOW_MIN: "Netto-Zufluss unter Minimum",
  NO_NET_INFLOW: "Kein Netto-Zufluss",
  NON_SOL_QUOTE: "Quote nicht in SOL",
  PASSED: "Bestanden",
  ILLIQUID: "Illiquide",
  INACTIVE: "Inaktiv",
  HISTORY_BELOW_LIQUIDITY: "Historie unter Liquidität",
  // follows
  CONTINUOUS: "Lückenlos",
  GAPPED: "Mit Lücken",
  NO_TRADE_YET: "Noch kein Umsatz",
  POST_LAUNCH: "Nach dem Launch",
  QUIET_NO_TRADE: "Ruhig, kein Umsatz",
  STREAM_END: "Laufende",
  // interim state of a running pilot
  LIVE: "Vorläufig: Zwischenstand des laufenden Piloten nachgespielt",
  EXIT_PENDING_RUN_ONGOING: "Lauf läuft: Exit noch nicht belegt",
  NOT_PROVABLE_OPEN_POSITION_EXIT_PENDING:
    "Nicht belegbar: offene Position, Exit noch ausstehend",
  LIVE_STATE_STALE: "Zwischenstand veraltet: der Runner schreibt nicht mehr",
  LIVE_JOURNAL_INCOMPLETE: "Zwischenstand unvollständig (Journal gekürzt)",
  // recompute
  MATCH: "Nachrechnung = Studie",
  MISMATCH: "Nachrechnung ≠ Studie",
  NOT_NEEDED: "Nicht nötig (keine Einzelposition außerhalb AGENTS)",
  NOT_APPLICABLE: "Nicht anwendbar",
  UNAVAILABLE: "Nicht möglich",
};

export function word(code: string | null | undefined): string {
  if (code === null || code === undefined || code === "") return "unbekannt";
  if (WORDS[code]) return WORDS[code];
  if (code.startsWith("LIVE_STATE_NOT_SHOWN:"))
    return `Zwischenstand nicht lesbar (${untrustedText(code.slice(21), 60)})`;
  if (code.startsWith("STREAM_END:")) {
    const rest = code.slice("STREAM_END:".length);
    return `Laufende: ${WORDS[rest] ?? untrustedText(rest)}`;
  }
  if (code.startsWith("PARTIAL:"))
    return `Teilweise (${untrustedText(code.slice(8))})`;
  return untrustedText(code, 80);
}

// Sorted (largest first) entries of a counter.
export function counts(value: Record<string, number> | null | undefined) {
  return Object.entries(value ?? {}).sort((a, b) => b[1] - a[1]);
}

export function isBook(book: AnyBook): book is Book {
  return book.available;
}

// The realized equity line of one book, in SOL, with time as epoch ms.
export function equitySeries(book: Book): { t: number; sol: number }[] {
  return book.equity.points
    .filter((point) => point.at !== null)
    .map((point) => ({
      t: new Date(point.at as string).getTime(),
      sol: solNumber(point.lamports),
    }))
    .filter((point) => Number.isFinite(point.t));
}

export function allPositions(books: AnyBook[]): Position[] {
  return books
    .filter(isBook)
    .flatMap((book) => book.positions ?? [])
    .sort((a, b) =>
      String(a.entry.fill_at).localeCompare(String(b.entry.fill_at)),
    );
}
