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
  } | null;
  liquidity: { quote_raw: string; sol: string | null } | null;
  fdv: { quote_raw: string; sol: string | null; basis: string } | null;
  score: LaunchScore | null;
  evidence_quality: Quality;
  finality: string;
  flags: string[];
  missing_at_detection: string[];
  unknown_fields: string[];
  safety: Safety;
}

export interface OutcomeMeasurement {
  reference_price: string | null;
  end_price: string | null;
  price_change: string | null;
  max_rise: string | null;
  max_drawdown: string | null;
  trades: number;
  buys: number;
  sells: number;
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
    measured_at: string | null;
    measurement: OutcomeMeasurement | null;
  }[];
  outcome_note: string;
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

export interface LaunchPage {
  now: string;
  total: number;
  items: Launch[];
  sort: SortKey;
}

export interface SolanaStatus {
  now: string;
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
}

// --- the proxy boundary ------------------------------------------------------

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const ALLOWED = [/^status$/, /^launches$/, new RegExp(`^launches/${UUID}$`)];
const QUERY: Record<string, RegExp> = {
  sort: /^(age|score)$/,
  phase: /^(BONDING_CURVE|CURVE_COMPLETE|MIGRATED)$/,
  quality: /^(HIGH|MEDIUM|LOW|UNSCORED)$/,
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
  for (const [key, value] of search) {
    const rule = QUERY[key];
    if (rule && rule.test(value)) url.searchParams.set(key, value);
  }
  return url;
}

export async function readSolana<T>(path: string): Promise<T> {
  const response = await fetch(`/api/solana/${path}`, { cache: "no-store" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return (await response.json()) as T;
}

export function launchesPath(
  sort: SortKey,
  phase: Phase | null,
  quality: Quality | null,
): string {
  const query = new URLSearchParams({ sort, limit: "200" });
  if (phase) query.set("phase", phase);
  if (quality) query.set("quality", quality);
  return `launches?${query}`;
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

export function qualityTone(quality: Quality | null): Tone {
  if (quality === "HIGH") return "green";
  if (quality === "MEDIUM") return "orange";
  if (quality === "LOW") return "red";
  return "slate";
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
