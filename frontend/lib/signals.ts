// Signal Intelligence: response types, filters (their state is the URL), texts
// and the local watchlist. Everything here is read only: a filter, a scenario or
// a watchlist entry never changes a stored signal and asks no provider.

export const STRATEGIES = ["A", "B", "C", "D", "E"] as const;
export type StrategyId = (typeof STRATEGIES)[number];

// Strategy Research takes the colours of A to C from here.
export const STRATEGY: Record<StrategyId, { name: string; color: string }> = {
  A: { name: "Wallet-Nachahmung", color: "#255fe8" },
  B: { name: "Wallet-Konsens", color: "#0a9a7b" },
  C: { name: "Marktmuster", color: "#8e4fe0" },
  D: { name: "Bestätigter Konsens", color: "#c77700" },
  E: { name: "Akkumulation", color: "#c2407a" },
};

export const COLUMNS = [
  "WATCH",
  "REVIEW",
  "SIGNAL",
  "OPEN",
  "CLOSED",
  "REJECTED",
] as const;
export type ColumnId = (typeof COLUMNS)[number];
export type Shape =
  "circle" | "diamond" | "triangle" | "square" | "ring" | "cross";

// Colour AND shape: a phase is never told apart by colour alone.
export const COLUMN: Record<
  ColumnId,
  { name: string; hint: string; color: string; radar: string; shape: Shape }
> = {
  WATCH: {
    name: "Beobachtung",
    hint: "Auslöser erkannt",
    color: "#5d708c",
    radar: "#b9c7dd",
    shape: "circle",
  },
  REVIEW: {
    name: "In Prüfung",
    hint: "Belege fehlen noch",
    color: "#b06a00",
    radar: "#f3b544",
    shape: "diamond",
  },
  SIGNAL: {
    name: "Paper-Signal",
    hint: "alle Prüfungen bestanden",
    color: "#255fe8",
    radar: "#6fa0ff",
    shape: "triangle",
  },
  OPEN: {
    name: "Offen",
    hint: "Ausstieg offen oder ungeklärt",
    color: "#067a63",
    radar: "#35d6b0",
    shape: "square",
  },
  CLOSED: {
    name: "Beendet",
    hint: "Ausstieg belegt",
    color: "#7a45c9",
    radar: "#c9a5ff",
    shape: "ring",
  },
  REJECTED: {
    name: "Abgelehnt",
    hint: "abgelehnt oder abgelaufen",
    color: "#c23d55",
    radar: "#ff8d9b",
    shape: "cross",
  },
};

export const VIEWS = [
  ["radar", "Radar"],
  ["pipeline", "Pipeline"],
  ["rejected", "Abgelehnt"],
  ["performance", "Performance"],
  ["method", "Methodik"],
] as const;
export type View = (typeof VIEWS)[number][0];

export const TABS = [
  ["overview", "Übersicht"],
  ["evidence", "Belege"],
  ["scenario", "Szenario"],
  ["agents", "Agenten"],
] as const;
export type Tab = (typeof TABS)[number][0];

// --- filters ------------------------------------------------------------------------------

export const PHASES: Record<string, string> = {
  SIDEWAYS: "Seitwärtsbewegung",
  UPTREND: "Aufwärtstrend",
  DOWNTREND: "Abwärtstrend",
  BREAKOUT: "Ausbruch",
  PULLBACK: "Rücksetzer",
  REVIVAL: "Wiederbelebung",
  UNKNOWN: "Unbekannt",
};
export const CLASSES: Record<string, string> = {
  NEW: "Neuer Launch",
  YOUNG: "Junger Token",
  OLDER: "Älterer Token",
  OLDER_LIQUID: "Älter und liquide",
  PERSISTENT: "Dauerhaft aktiv",
  ESTABLISHED: "Etabliert",
  MIGRATED: "Migriert",
  UNKNOWN: "Unbekannt",
};
export const SECURITY: Record<string, string> = {
  PASS: "Bestanden",
  REJECTED: "Nicht bestanden",
  STALE: "Veraltet",
  INCOMPLETE: "Unvollständig",
  UNKNOWN: "Nicht geprüft",
};
export const QUALITY: Record<string, string> = {
  COMPLETE: "Vollständig",
  PARTIAL: "Lückenhaft",
  RECONSTRUCTED: "Nachträglich",
};
export const SAMPLE: Record<string, string> = {
  DEVELOPMENT: "Entwicklung",
  FORWARD: "Vorwärtsprüfung",
};
export const PRIORITY: Record<string, string> = {
  HIGH: "Hoch (ab 60)",
  MEDIUM: "Mittel (30 bis 60)",
  LOW: "Niedrig (unter 30)",
};
export const SPANS: Record<string, string> = {
  "24h": "24 Stunden",
  "7d": "7 Tage",
  "30d": "30 Tage",
  "90d": "90 Tage",
};
const HOURS: Record<string, number> = {
  "24h": 24,
  "7d": 168,
  "30d": 720,
  "90d": 2160,
};
export const STATES: Record<string, string> = {
  OBSERVED: "Beobachtet",
  UNDER_REVIEW: "In Prüfung",
  WAITING_FOR_EVIDENCE: "Wartet auf Belege",
  REJECTED: "Abgelehnt",
  EXPIRED: "Abgelaufen",
  PAPER_SIGNAL: "Paper-Signal",
  PAPER_OPEN: "Paper offen",
  PAPER_CLOSED: "Paper beendet",
  UNRESOLVED: "Ausstieg ungeklärt",
  INVALIDATED: "Ungültig geworden",
};
export const STATUS: Record<string, string> = {
  PASS: "bestanden",
  REJECTED: "nicht bestanden",
  STALE: "veraltet",
  INCOMPLETE: "unvollständig",
  UNKNOWN: "unbekannt",
  NOT_APPLICABLE: "entfällt",
};
export const REJECTIONS: Record<string, string> = {
  LOSS_AVOIDED: "Verlust vermieden",
  MISSED: "Mögliche Gelegenheit verpasst",
  REQUIRED: "Ablehnung fachlich erforderlich",
  UNDECIDABLE: "Wirtschaftlich unentscheidbar",
  NO_DATA: "Fehlende Daten",
  PENDING: "Noch offen",
};

export const CHECKS: Record<string, string> = {
  security: "Sicherheitsprüfung",
  creator: "Creator-Verhalten",
  program: "Token-Programm",
  venue: "Handelsplatz",
  liquidity: "Liquidität",
  activity: "Handelsaktivität",
  data: "Datenqualität",
  manipulation: "Manipulationshinweise",
  entry: "Einstieg belegbar",
  exit: "Ausstieg modellierbar",
  costs: "Kostenrechnung",
  limits: "Risikogrenzen",
  history: "Wallet-Vorgeschichte",
  age: "Token-Alter",
  liquidity_usd: "Liquidität in USD",
  hours: "Aktive Stunden",
  steps: "Aktive Intervalle",
  groups: "Unabhängige Gruppen",
  positive: "Positive Vorgeschichte",
  volume: "Volumenanstieg",
};
// The level belongs to a strategy: the filter shows the signals of the strategies on it.
export const STAGES: Record<string, string> = {
  INSUFFICIENT_DATA: "Datenbasis reicht nicht",
  EXPLORATORY: "Explorativ ausgewertet",
  CANDIDATE: "Kandidat für die Vorwärtsprüfung",
  FORWARD_TESTING: "Vorwärtsprüfung läuft",
  VALIDATED: "Vorwärts bestätigt",
  FAILED: "Nicht bestätigt",
  DEGRADED: "Nach Bestätigung verschlechtert",
};

const named = (values: Record<string, string>) => Object.keys(values);
const KNOWN: Record<string, readonly string[]> = {
  strategy: STRATEGIES,
  column: COLUMNS,
  state: named(STATES),
  market_class: named(CLASSES),
  phase: named(PHASES),
  priority: named(PRIORITY),
  security: named(SECURITY),
  quality: named(QUALITY),
  sample: named(SAMPLE),
  span: named(SPANS),
  rejection: named(REJECTIONS),
  stage: named(STAGES),
};
const BASE58 = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
export const FILTER_KEYS = [
  ...Object.keys(KNOWN),
  "q",
  "wallet",
  "reason",
  "watched",
];
export type Filters = Record<string, string>;

// A link to "the signals of X" shows exactly those: every other filter and the
// open panel go, so no leftover choice silently narrows the result.
export function only(values: Filters): Record<string, string> {
  return {
    ...Object.fromEntries(FILTER_KEYS.map((key) => [key, ""])),
    signal: "",
    reiter: "",
    punkt: "",
    ansicht: "",
    ...values,
  };
}

export function signalsHref(values: Filters): string {
  return `/solana/signal-intelligence?${new URLSearchParams(values)}`;
}

// Only known values count: an edited link never asks for something else.
export function filtersOf(search: URLSearchParams): Filters {
  const found: Filters = {};
  for (const key of FILTER_KEYS) {
    const value = search.get(key) ?? "";
    if (!value) continue;
    if (KNOWN[key] && !KNOWN[key].includes(value)) continue;
    if (key === "wallet" && !BASE58.test(value)) continue;
    if (key === "reason" && !/^[a-z_]{1,30}$/.test(value)) continue;
    if (key === "watched" && value !== "1") continue;
    if (key === "q" && !/^[^\p{C}]+$/u.test(value)) continue;
    found[key] = key === "q" ? [...value].slice(0, 60).join("") : value;
  }
  return found;
}

export function signalQuery(
  filters: Filters,
  watched: readonly string[],
  now: number,
  extra: Record<string, string> = {},
): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (!value) continue;
    if (key === "span") {
      // Whole minutes: the same view does not read again on every render.
      const minute = Math.floor(now / 60_000) * 60_000;
      query.set(
        "since",
        new Date(minute - HOURS[value] * 3_600_000)
          .toISOString()
          .replace(".000", ""),
      );
    } else if (key === "watched") query.set("mints", watched.join(","));
    else query.set(key, value);
  }
  for (const [key, value] of Object.entries(extra)) query.set(key, value);
  return query.toString();
}

export function signalPath(part: string, query = ""): string {
  const path = part ? `signal-intelligence/${part}` : "signal-intelligence";
  return query ? `${path}?${query}` : path;
}

// --- watchlist (this browser only) ----------------------------------------------------------

const STORE = "rh-agents.signals.watchlist.v1";
export const WATCH_LIMIT = 100;
const EMPTY: string[] = [];
let cached: { text: string | null; value: string[] } = {
  text: null,
  value: EMPTY,
};
const listeners = new Set<() => void>();

export function readWatchlist(): string[] {
  if (typeof window === "undefined") return EMPTY;
  let text: string | null = null;
  try {
    text = window.localStorage.getItem(STORE);
  } catch {
    return cached.value; // storage is blocked: the list lives as long as the page
  }
  if (text === cached.text) return cached.value;
  let value = EMPTY;
  try {
    const parsed: unknown = JSON.parse(text ?? "[]");
    if (Array.isArray(parsed))
      value = parsed
        .filter((x): x is string => typeof x === "string" && BASE58.test(x))
        .slice(0, WATCH_LIMIT);
  } catch {
    value = EMPTY;
  }
  cached = { text, value };
  return value;
}

// False when the list is full: nothing the user marked is dropped silently.
export function toggleWatched(mint: string): boolean {
  const current = readWatchlist();
  const on = current.includes(mint);
  if (!on && current.length >= WATCH_LIMIT) return false;
  const next = on ? current.filter((x) => x !== mint) : [mint, ...current];
  const text = JSON.stringify(next);
  try {
    window.localStorage.setItem(STORE, text);
    cached = { text, value: next };
  } catch {
    cached = { text: cached.text, value: next };
  }
  listeners.forEach((notify) => notify());
  return true;
}

export function onWatchlist(notify: () => void): () => void {
  listeners.add(notify);
  window.addEventListener("storage", notify);
  return () => {
    listeners.delete(notify);
    window.removeEventListener("storage", notify);
  };
}
export const noWatchlist = () => EMPTY;

// --- formats --------------------------------------------------------------------------------

export function span(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds))
    return "–";
  const s = Math.max(0, seconds);
  if (s < 90) return `${Math.round(s)} s`;
  if (s < 5_400) return `${Math.round(s / 60)} min`;
  if (s < 172_800)
    return `${(s / 3_600).toLocaleString("de-DE", { maximumFractionDigits: 1 })} h`;
  return `${Math.round(s / 86_400)} Tage`;
}

// A duration that is a bound is rounded so that it stays one: 95 s are not "at least 2 min".
function bound(
  seconds: number | null | undefined,
  round: (value: number) => number,
): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds))
    return "unbekannt";
  const s = Math.max(0, seconds);
  // What a sum of fractions leaves behind is no further step.
  const to = (value: number) =>
    round(
      Math.abs(value - Math.round(value)) < 1e-6 ? Math.round(value) : value,
    );
  const one = (value: number) =>
    (to(value * 10) / 10).toLocaleString("de-DE", { maximumFractionDigits: 1 });
  if (s < 60) return `${one(s)} s`;
  if (s >= 5_400) return `${one(s / 3_600)} h`;
  const whole = to(s);
  return whole % 60
    ? `${Math.floor(whole / 60)} min ${whole % 60} s`
    : `${whole / 60} min`;
}
export const atLeast = (seconds: number | null | undefined) =>
  bound(seconds, Math.floor);
export const atMost = (seconds: number | null | undefined) =>
  bound(seconds, Math.ceil);

export function since(at: string | null, now: number): string {
  return at === null ? "–" : span((now - Date.parse(at)) / 1_000);
}

const STAMP = new Intl.DateTimeFormat("de-DE", {
  timeZone: "Europe/Berlin",
  day: "2-digit",
  month: "2-digit",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
});
export function stamp(at: string | null | undefined): string {
  return at ? STAMP.format(Date.parse(at)) : "–";
}

export function decimal(value: number | null | undefined, digits = 1): string {
  return value === null || value === undefined || !Number.isFinite(value)
    ? "–"
    : value
        .toLocaleString("de-DE", {
          minimumFractionDigits: digits,
          maximumFractionDigits: digits,
        })
        .replace("-", "−");
}

export function tokenName(item: {
  symbol: string | null;
  mint: string;
}): string {
  return item.symbol || `${item.mint.slice(0, 4)}…${item.mint.slice(-4)}`;
}

// --- radar ----------------------------------------------------------------------------------

export interface Point<T> {
  item: T;
  x: number;
  y: number;
}

// The distance to the centre is the priority. The angle only spreads the points
// (derived from the key, so a point keeps its place) and gives way to others.
export function place<T extends { key: string; priority: number | null }>(
  items: readonly T[],
  radius: number,
): Point<T>[] {
  const placed: Point<T>[] = [];
  items.forEach((item, index) => {
    const share = Math.min(100, Math.max(0, item.priority ?? 0)) / 100;
    const distance = radius * (0.1 + 0.88 * (1 - share));
    const seed = parseInt(item.key.slice(0, 8), 16) || index;
    let angle = ((seed % 3_600) / 3_600) * 2 * Math.PI;
    let best = { angle, gap: -1 };
    for (let step = 0; step < 48; step++) {
      const x = Math.cos(angle) * distance;
      const y = Math.sin(angle) * distance;
      const gap = placed.reduce(
        (least, p) =>
          // Labels are wide: a neighbour beside is closer than one above.
          Math.min(least, Math.hypot((p.x - x) / 1.9, p.y - y)),
        Infinity,
      );
      if (gap > best.gap) best = { angle, gap };
      if (gap >= 26) break;
      angle += 2.399963; // golden angle: tries spread over the whole circle
    }
    placed.push({
      item,
      x: Math.cos(best.angle) * distance,
      y: Math.sin(best.angle) * distance,
    });
  });
  return placed;
}

// Which points carry their name, and on which side: only where it covers neither
// another mark nor another name. The first points of the list are asked first.
export function captions<T extends { key: string }>(
  points: readonly Point<T>[],
  nameOf: (item: T) => string,
  most: number,
  edge: number,
): Map<string, "start" | "end"> {
  const found = new Map<string, "start" | "end">();
  const taken: [number, number, number, number][] = [];
  for (const { item, x, y } of points) {
    if (found.size >= most) break;
    if (found.has(item.key)) continue;
    const width = nameOf(item).length * 6.8;
    for (const side of ["start", "end"] as const) {
      const from = side === "start" ? x + 11 : x - 11 - width;
      const box = [from, y - 8, from + width, y + 8] as const;
      if (Math.abs(from) > edge || Math.abs(from + width) > edge) continue;
      const onMark = points.some(
        (p) =>
          p.item !== item &&
          p.x > box[0] - 7 &&
          p.x < box[2] + 7 &&
          p.y > box[1] - 6 &&
          p.y < box[3] + 6,
      );
      const onName = taken.some(
        (b) => b[0] < box[2] && b[2] > box[0] && b[1] < box[3] && b[3] > box[1],
      );
      if (onMark || onName) continue;
      found.set(item.key, side);
      taken.push([...box]);
      break;
    }
  }
  return found;
}

// --- response types -------------------------------------------------------------------------

export type Answer<T> =
  | ({ available: true } & T)
  | { available: false; reason: string; text: string };

export interface Item {
  key: string;
  strategy: StrategyId;
  mint: string;
  symbol: string | null;
  name: string | null;
  state: string;
  state_name: string;
  column: ColumnId;
  reason: string;
  reason_text: string;
  market_class: string;
  phase: string;
  security: string;
  quality: string;
  score: number | null;
  possible: number | null;
  priority: number | null;
  groups: number | null;
  wallets: number | null;
  liquidity: number | null;
  age_seconds: number | null;
  expected: number | null;
  expected_low: number | null;
  cases: number;
  net: number | null;
  outcome: string | null;
  rejection: string | null;
  mode: string;
  sample: string;
  is_fixture: boolean;
  failed: string[]; // the names of the checks not passed
  qualified: boolean | null;
  signal_at: string;
  valid_until: string | null;
  decided_at: string | null;
}

export type Page = {
  total: number;
  limit: number;
  offset: number;
  items: Item[];
};
export type Radar = Page & { hidden: number };

export interface Overview {
  now: string;
  columns: { key: ColumnId; name: string; count: number }[];
  states: Record<string, number>;
  total: number;
  fixtures: number;
  by: Record<string, Record<string, number>>;
  period: { from: string | null; until: string | null };
  service: {
    state: string;
    name: string;
    heartbeat_at: string | null;
    last_error: string | null;
    activation: string;
  };
  last_run: {
    finished_at?: string;
    started_at?: string;
    state?: string;
  } | null;
  source: {
    trade: string | null;
    launch: string | null;
    read_at?: string;
    stale: boolean;
  } | null;
  markets_waiting: number;
  stages: Record<string, Stage>;
  frozen: Record<string, string | null>;
  rules_version: string;
}

export interface Stage {
  stage: string;
  source: string;
  frozen_at?: string | null;
  needed?: number;
  forward?: number;
  development?: number;
  horizons_evaluated?: number;
  verdicts?: Record<string, string>;
}

export interface Pipeline {
  columns: {
    key: ColumnId;
    name: string;
    total: number;
    hidden: number;
    states: string[];
    items: Item[];
  }[];
}

export interface Parts {
  gross: number;
  net: number;
  trading: number;
  impact: number;
  slippage: number;
  network: number;
  priority: number;
  tip: number;
  rent: number;
}

export interface Settled {
  status: string;
  reason: string | null;
  entry_at: string | null;
  exit_at: string | null;
  hold: number | null;
  parts: Parts | null;
  trigger: string | null;
  impact_flag: boolean;
}

export interface Provenance {
  source: string;
  event_at: string;
  available_at: string;
  measured_at: string | null;
  computed_at: string;
  quality: string;
  complete: boolean;
}

export interface Gate {
  key: string;
  name: string;
  status: string;
  value: unknown;
  needed: string;
  reason: string | null;
  source: string;
  at: string | null;
}

export interface Component {
  key: string;
  name: string;
  points: number;
  of: number;
  applies: boolean;
  missing: string[];
  source: string;
  at: string;
  parts: {
    name: string;
    value: number | string | null;
    points: number;
    of: number;
    formula: string;
    missing: boolean;
  }[];
}

export interface Agent {
  agent: string;
  task: string;
  status: string;
  verdict: string;
  reason: string;
  evidence: string[];
  missing: string[];
  influence: string;
  at: string;
}

export interface Tally {
  active: number;
  unknown: number;
  of: number;
}

export interface Horizon {
  status: string;
  at: string;
  reason?: string;
  coverage: number;
  change?: number;
  best?: number;
  worst?: number;
}

export interface Timing {
  event_at: string | null;
  received_at: string | null;
  detected_at: string | null;
  decided_at: string | null;
  stored_at: string | null;
  stored_by: string | null;
  stored_basis: string;
  evidence_at: string | null;
  evidence_basis: string;
  evidence_unchecked?: string[]; // an older server does not say so
  basis: string;
  basis_text: string;
  order: string;
  class: string;
  class_text: string;
  visible_at: string | null;
  valid_until: string | null;
  left_when_stored: number | null;
  delay: number;
  modelled_entry_at: string | null;
  earliest_entry_at: string | null;
  reachable: "YES" | "NO" | "UNKNOWN";
  reasons: string[];
  labels: { key: string; text: string }[];
  slowest: { text: string; seconds: number } | null;
  proofs: {
    name: string;
    status: string;
    reason: string | null;
    at: string | null;
  }[];
}

export interface Detail {
  signal: Item;
  timing?: Timing | null;
  computed_at: string;
  rules_version: string;
  price_before: [number, number][];
  candidate: {
    available_at: string;
    lead: string | null;
    dependence: string[];
    market: {
      venue: string;
      market_kind: string;
      age_seconds: number | null;
      age_basis: string | null;
      liquidity_lamports: number | null;
      liquidity_usd: number | null;
      steps: Tally | null;
      hours: Tally | null;
      market_class: string;
      phase: string;
      provenance: Provenance;
      market_intelligence: { status: string; score: number | null } | null;
    };
    security: {
      status: string;
      reasons: string[];
      facts: Record<string, unknown>;
      provenance: Provenance;
    };
    execution: {
      size: number;
      impact: number | null;
      round_trip_cost: number | null;
      realistic_size: number | null;
      provenance: Provenance;
    };
    wallets: {
      address: string;
      group: string;
      prior_closed: number;
      prior_net: number;
      known_then: boolean;
      bought_lamports: number;
    }[];
    features: Record<string, unknown>;
  };
  decision: {
    state: string;
    decided_at: string;
    valid_until: string | null;
    mode: string;
    score: number | null;
    score_possible: number | null;
    gates: Gate[];
    components: Component[];
    agents: Agent[];
    expected: {
      status: string;
      mean: number | null;
      low: number | null;
      high?: number | null;
      as_of?: string | null;
      cases: number;
      tokens: number;
      unresolved: number;
      scope: string;
    };
  } | null;
  decisions: {
    seq: number;
    state: string;
    state_name: string;
    reason: string;
    decided_at: string;
    recorded_at: string;
    mode: string;
  }[];
  history: {
    state: string;
    state_name: string;
    at: string;
    reason: string;
    recorded_at: string;
  }[];
  outcome: {
    base_at: string;
    path: [number, number][];
    horizons: Record<string, Horizon>;
    primary: Settled;
    exits: Record<string, Settled>;
  } | null;
  plan: {
    entry: string;
    exit: string;
    size: number;
    cost: string;
    invalidation: string[];
  };
  same_opportunity: Item[];
  signals_of_token: number;
  profiles: Record<string, Profile>;
  profiles_at: string | null;
}

export interface Scenario {
  chosen: { delay: number; size: number; cost: string; exit: string };
  primary: boolean;
  computable: boolean;
  reason: string | null;
  cases: number;
  tokens: number;
  unresolved: number;
  no_entry: number;
  gross: number | null;
  net: number | null;
  costs: number | null;
  impact: number | null;
  delay_effect: number | null;
  low: number | null;
  high: number | null;
  conservative: number | null;
  basis: string;
  scope: string;
  own: Settled;
  options: {
    delays: number[];
    sizes: number[];
    costs: Record<string, string>;
    exits: Record<string, string>;
  };
}

export type RejectedItem = Omit<Item, "failed"> & {
  failed: { key: string; name: string; status: string }[];
  horizons: Record<string, Horizon>;
  result: Settled | null;
  rejection_name: string | null;
};
export type Rejected = Omit<Page, "items"> & {
  items: RejectedItem[];
  as_of: string | null;
  summary: {
    total: number;
    classes: Record<string, number>;
    avoided: number;
    missed: number;
    reasons: { key: string; name: string; count: number }[];
    filters: {
      key: string;
      name: string;
      stopped: number;
      open: number;
      alone: number;
      measured: number;
      mean_stopped: number | null;
      mean_passed: number | null;
      losses_avoided: number;
      gains_excluded: number;
    }[];
  } | null;
};

export type Interval =
  | { status: "COMPUTED"; low: number; high: number }
  | { status: "NOT_COMPUTABLE"; reason: string };
export interface Summary {
  status: string;
  signals: number;
  qualified?: number;
  entered: number;
  pending: number;
  unresolved: number;
  unresolved_share: number | null;
  repeated: number;
  no_entry: Record<string, number>;
  expected: number | null;
  low: number | null;
  conservative: number | null;
  needed: number | null;
  average_win: number | null;
  average_loss: number | null;
  figures: {
    positions: number;
    tokens?: number;
    days?: number;
    net?: number;
    gross?: number;
    mean?: number;
    median?: number;
    hit_rate?: number;
    profit_factor?: number | null;
    max_drawdown?: number;
    hold_mean?: number;
    trading?: number;
    slippage?: number;
    network?: number;
    priority?: number;
    interval?: Interval;
  };
  intervals: Record<string, Interval>;
  curve?: { at: string; net: number; drawdown: number; n: number }[];
  distribution?: { label: string; count: number }[];
  costs?: Record<string, { positions: number; mean: number | null }>;
}
export type SampleId = "secure" | "research";
export interface Performance {
  period: string;
  samples: Record<SampleId, string>;
  result: {
    from: string | null;
    until: string | null;
    truncated?: boolean;
    strategies: Record<StrategyId, Record<SampleId, Summary>>;
  } | null;
  stages: Record<string, Stage>;
  stage_names: Record<string, string>;
}

export interface GridRow {
  name: string;
  factor: string;
  value: string | number;
  primary: boolean;
  positions: number;
  unresolved: number;
  mean: number | null;
  median: number | null;
  low: number | null;
  high: number | null;
  hold: number | null;
  hit_rate: number | null;
}
export interface Slice {
  value: string;
  signals: number;
  positions: number;
  unresolved: number;
  mean: number | null;
  low: number | null;
  hit_rate: number | null;
}
export interface Preference {
  value: string;
  share: number | null;
  known: number;
  of: number;
}
export interface Profile {
  positions: number;
  net: number;
  phase: Preference;
  age: Preference;
  liquidity: Preference;
  hour: Preference;
  entry_age: number | null;
  hold: number | null;
  stability: string;
  by_class: {
    market_class: string;
    positions: number;
    net: number;
    mean: number | null;
    status: string;
  }[];
}
export interface Book {
  name: string;
  capital: number;
  entries: number;
  closed: number;
  pending: number;
  realised: number | null;
  drawdown: number | null;
  most_open: number;
  free: number;
  unresolved_capital?: number;
}
export interface Research {
  as_of: string | null;
  samples: Record<SampleId, string>;
  exits: Record<string, string>;
  modes: Record<string, string>;
  conspicuous_group: string[];
  deep: {
    grid: {
      variant: string;
      signals: number;
      positions: number;
      tokens: number;
      unresolved: number;
      mean: number | null;
      low: number | null;
      tests: number;
      survives_correction: boolean;
    }[];
    baselines: Record<
      string,
      { name: string; rule: string } & Record<SampleId, Summary>
    >;
    strategies: Record<
      StrategyId,
      Record<
        SampleId,
        { grid: GridRow[]; by_class: Slice[]; by_phase: Slice[] }
      >
    >;
    comparisons: {
      sample: SampleId;
      left: string;
      right: string;
      status: string;
      observed: number | null;
      low: number | null;
      high: number | null;
      positions: [number, number];
      survives_correction?: boolean;
    }[];
  } | null;
  books: Record<SampleId, Record<StrategyId | "ALL", Book>> | null;
  ablation: Record<
    string,
    {
      cases: number;
      score: number | null;
      components: Record<
        string,
        { alone: number | null; without: number | null; gain: number | null }
      >;
      overlap: {
        pair: [string, string];
        correlation: number;
        double: boolean;
      }[];
    }
  > | null;
  wallets:
    | {
        address: string;
        signals: number;
        positions: number;
        tokens: number;
        net: number;
        mean: number;
        label: string;
        by_delay: Record<string, number | null>;
        profile: Profile | null;
      }[]
    | null;
}

export interface Methodology {
  rules_version: string;
  strategies: Record<
    StrategyId,
    { name: string; rule: string; variant: string; origin: string }
  >;
  states: Record<string, string>;
  components: {
    key: string;
    name: string;
    of: number;
    not_applicable: string[];
  }[];
  gates: Record<string, string>;
  stages: Record<string, string>;
  exits: Record<string, { name: string; rule: string }>;
  agents: Record<string, string>;
  baselines: Record<string, { name: string; rule: string }>;
  hypotheses: {
    id: string;
    strategy: string;
    rule: string;
    criterion: string;
    exclusions: string;
    evaluated_after_hours: number[];
    minimums: { positions: number; tokens: number; days: number };
  }[];
}
