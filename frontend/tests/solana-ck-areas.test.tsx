import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { CockpitShell } from "@/components/solana/ck/shell";
import { OverviewArea } from "@/components/solana/ck/areas/overview";
import { TokenArea } from "@/components/solana/ck/areas/tokens";
import { RugArea } from "@/components/solana/ck/areas/rug";
import { MonitoringArea } from "@/components/solana/ck/areas/monitoring";
import { SystemArea } from "@/components/solana/ck/areas/system";
import { usePoll } from "@/components/solana/use-poll";
import {
  RULE_TEXT,
  runOptionLabel,
  signalTitle,
  type ApprovalView,
  type BudgetReport,
  type CollectionPlan,
  type MonitoringReport,
  type Overview,
  type QualityReport,
  type Replay,
  type RugReport,
  type RunCatalog,
  type RunCatalogEntry,
  type RunCoverage,
  type RunInfo,
  type Selection,
  type SignalLaunch,
  type SignalRule,
} from "@/lib/cockpit";
import type {
  Distribution,
  Launch,
  LaunchDetail,
  OutcomeQuality,
  OutcomeRanking,
} from "@/lib/solana";

// The shell reads its run from `?lauf=` and writes it with router.replace;
// both are driven from here.
const nav = vi.hoisted(() => ({
  pathname: "/solana",
  query: "",
  replace: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  usePathname: () => nav.pathname,
  useRouter: () => ({ replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

// Labelled UI fixture: synthetic values for component tests only. Run ids,
// mints, symbols and numbers are invented; nothing is copied from a database.
const RUN_A = "0a1b2c3d-0000-4000-8000-00000000000a";
const RUN_B = "0a1b2c3d-0000-4000-8000-00000000000b";
const RUN_UNKNOWN = "0a1b2c3d-0000-4000-8000-0000000000ff";
const LAUNCH = "1f2e3d4c-0000-4000-8000-000000000001";
const LAUNCH_2 = "1f2e3d4c-0000-4000-8000-000000000002";
const MINT = "SyntheticMint1111111111111111111111111111111";
const MINT_2 = "SyntheticMint2222222222222222222222222222222";
const CURVE = "SyntheticCurve111111111111111111111111111111";
const NOW = "2026-12-06T12:00:00Z";
const LONG_NAME = `<img src=x onerror="alert(1)">${"x".repeat(40)}`;
const FORBIDDEN =
  /\b(buy|sell|trade|trading|swap|order|approve|sign|execute|kauf\w*|verkauf\w*|handeln|handel|freigeben|freigabe|signieren|ausführen)\b/i;

function runInfo(
  id: string,
  name: string,
  overrides: Partial<RunInfo> = {},
): RunInfo {
  const day = id === RUN_A ? "05" : "06";
  return {
    run_id: id,
    label: name,
    approval_key: `SYNTHETIC_APPROVAL_${name}`,
    mode: "LIVE_OBSERVE",
    is_fixture: true,
    started_at: `2026-12-${day}T10:00:00Z`,
    scope_start: `2026-12-${day}T10:00:00Z`,
    stopped_at: `2026-12-${day}T11:00:00Z`,
    stop_reason: "DURATION_REACHED",
    duration_seconds: 3600,
    finished: true,
    ...overrides,
  };
}

const INFO_A = runInfo(RUN_A, "SYNTH-RUN-A", {
  finished: false,
  stopped_at: null,
  stop_reason: null,
});
const INFO_B = runInfo(RUN_B, "SYNTH-RUN-B");

function entry(info: RunInfo, launches: number): RunCatalogEntry {
  return {
    ...info,
    launches,
    dq_records: "STORED",
    launch_quality_records: launches,
    approval_credits_limit: 500,
    approval_requests_limit: 400,
    credits_reserved: 120,
    requests: 100,
  };
}

const CATALOG: RunCatalog = {
  runs: [entry(INFO_B, 40), entry(INFO_A, 12)],
  default_run_id: RUN_B,
  unattributed_launches: 0,
  overlaps: [],
  attribution: "Synthetic attribution note.",
};

function selectionFor(run: string | null): Selection {
  if (run === "all")
    return {
      scope: "ALL",
      run_id: null,
      label: "ALL_RUNS",
      mixed: true,
      note: "ALL_RUNS: values of different runs are combined",
    };
  const id = run ?? RUN_B;
  return {
    scope: "RUN",
    run_id: id,
    label: id === RUN_A ? "SYNTH-RUN-A" : "SYNTH-RUN-B",
    mixed: false,
    note: null,
  };
}

function scopedRuns(selection: Selection): RunInfo[] {
  if (selection.scope === "ALL") return [INFO_B, INFO_A];
  return [selection.run_id === RUN_A ? INFO_A : INFO_B];
}

function status(mode: string, reason: string | null = null) {
  return {
    now: NOW,
    connection: {
      display_mode: mode,
      data_mode: mode === "FIXTURE" ? "FIXTURE" : "LIVE_OBSERVE",
      connected: mode === "LIVE_OBSERVE",
      reason,
    },
  };
}

// --- overview --------------------------------------------------------------------

function signalLaunch(): SignalLaunch {
  return {
    launch_id: LAUNCH,
    mint: MINT,
    symbol: "<b>SYNA</b>",
    name: "Synthetic A",
    creator: "SyntheticCreator111111111111111111111111111",
    discovered_at: "2026-12-06T10:05:00Z",
    review: 1,
    watch: 1,
    context: 1,
    signals: [
      {
        code: "HOLDER_CONCENTRATION",
        level: "REVIEW",
        value: "0.62",
        basis: "MEASURED",
        evidence: { source: "HOLDERS" },
        limit: "Synthetic English limit.",
      },
      {
        code: "PRICE_DROP_OBSERVED",
        level: "WATCH",
        value: "-0.6",
        basis: "MEASURED",
        evidence: { source: "OUTCOME" },
        limit: "Synthetic English limit.",
      },
      {
        code: "MAYHEM_MODE",
        level: "CONTEXT",
        value: "MAYHEM",
        basis: "MEASURED",
        evidence: { source: "LAUNCH_QUALITY" },
        limit: "Synthetic English limit.",
      },
    ],
  };
}

function overview(selection: Selection): Overview {
  return {
    now: NOW,
    selection,
    observation: {
      latest_run: INFO_B,
      running: false,
      runs: 2,
      active_processes: "NONE started by the cockpit",
    },
    discovery: {
      launches: 40,
      phases: { BONDING_CURVE: 37, CURVE_COMPLETE: 3 },
      modes: { STANDARD: 30, MAYHEM: 8, UNKNOWN: 2 },
      mode_basis: "MIXED",
      migrations_matched: null,
      migrations_unmatched: null,
    },
    coverage: {
      dq_records: [
        { run: "SYNTH-RUN-B", dq_records: "HISTORICAL_NO_DQ_RECORDS" },
      ],
      value_classes: {
        MEASURED: 11,
        NOT_COMPARABLE: 7,
        MEASURED_WITHOUT_DQ: 2,
        PENDING: 5,
        MISSING: 3,
        TERMINAL_STATUS: 1,
      },
      creation_time_unknown: 40,
      holders_read: 0,
    },
    anomalies: {
      launches_review: 1,
      launches_watch: 2,
      by_code: { HOLDER_CONCENTRATION: 1, MAYHEM_MODE: 1 },
      top_review: [signalLaunch()],
      note: "Signals for review, not a rug classification.",
    },
    budget: [
      {
        run: "SYNTH-RUN-B",
        approval_credits_limit: 500,
        credits_reserved: 120,
        credits_billed: null,
        billed_basis: "NOT_CONFIRMED_BY_PROVIDER",
      },
    ],
  };
}

// --- token discovery -------------------------------------------------------------

type TokenRow = Launch & {
  run_label?: string | null;
  time_sources?: {
    creation: { at: string | null; basis: string | null; quality: string };
    created_no_later_than: string | null;
    observed_at: string;
  };
};

// A launch whose creation time is NOT from a block time: `created_at` holds a
// receive time that must never be shown as the creation.
function launch(overrides: Partial<TokenRow> = {}): TokenRow {
  return {
    id: LAUNCH,
    is_fixture: true,
    source: "PUMP_FUN",
    mint: MINT,
    curve_account: CURVE,
    name: LONG_NAME,
    symbol: "<b>SYNA</b>",
    phase: "BONDING_CURVE",
    discovered_at: "2026-12-06T11:59:00Z",
    created_at: "2026-12-06T11:58:58Z",
    created_at_basis: "RECEIVED_AT",
    age_seconds: 60,
    age_basis: "RECEIVED_AT",
    detection_latency_ms: null,
    price: null,
    liquidity: null,
    fdv: null,
    score: null,
    evidence_quality: "UNSCORED",
    finality: "UNCHECKED",
    flags: [],
    missing_at_detection: [],
    unknown_fields: ["price"],
    safety: {
      status: "NOT_ASSESSED",
      trade_path: "NONE",
      notes: ["A high score is not a BUY approval."],
    },
    launch_mode: "UNKNOWN",
    liquidity_quality: "UNKNOWN",
    run_label: "SYNTH-RUN-B",
    time_sources: {
      creation: { at: null, basis: null, quality: "UNKNOWN" },
      created_no_later_than: "2026-12-06T11:59:00Z",
      observed_at: "2026-12-06T11:59:00Z",
    },
    ...overrides,
  };
}

const MEASURED_LAUNCH = launch({
  id: LAUNCH_2,
  mint: MINT_2,
  symbol: "SYNB",
  name: "Synthetic B",
  created_at: "2026-12-06T11:50:00Z",
  created_at_basis: "BLOCK_TIME",
  launch_mode: "STANDARD",
  price_quality: "VERIFIED",
  finality: "FINALIZED",
  run_label: "SYNTH-RUN-A",
  time_sources: {
    creation: {
      at: "2026-12-06T11:50:00Z",
      basis: "BLOCK_TIME",
      quality: "ON_CHAIN",
    },
    created_no_later_than: null,
    observed_at: "2026-12-06T11:51:00Z",
  },
});

function page(selection: Selection) {
  return {
    now: NOW,
    total: 120,
    items: [launch(), MEASURED_LAUNCH],
    selection,
  };
}

function quality(selection: Selection): QualityReport {
  return {
    now: NOW,
    selection,
    schema_version: 9,
    runs: scopedRuns(selection).map((run) => ({
      run,
      launches: 40,
      dq_records: "HISTORICAL_NO_DQ_RECORDS" as const,
      dq_records_note: "Synthetic: no DQ records were stored.",
      stored: {
        available: false,
        launch_quality: 0,
        launches_without_record: 40,
        by_mode: {},
        price_quality: {},
        liquidity_quality: {},
        outcome_quality: 0,
        outcome_by_status: {},
        outcome_pending: 0,
        outcome_comparable: 0,
        outcome_by_price_evidence: {},
        diagnostic_samples: 0,
        samples_by_class: {},
        schema_findings: 0,
        findings_by_kind: {},
      },
      derived: {
        basis: "DERIVED_AT_READ_TIME",
        launches: {
          by_mode: { STANDARD: 30, MAYHEM: 8, UNKNOWN: 2 },
          price_quality: { VERIFIED: 21, VIRTUAL_ADJUSTED: 9, UNKNOWN: 10 },
        },
        outcomes: {},
      },
      windows: {
        total: 0,
        with_dq_record: 0,
        without_dq_record: 0,
        by_window: {},
        value_classes: {},
      },
      time_sources: {
        launches: 40,
        creation_on_chain: 0,
        creation_unknown: 40,
        upper_bound_only: 40,
        sources: [],
        strategy: [],
      },
    })),
  };
}

const DISTRIBUTION: Distribution = {
  count: 0,
  min: null,
  p10: null,
  p25: null,
  median: null,
  p75: null,
  p90: null,
  max: null,
};

function outcomeQuality(
  comparable: boolean,
  reasons: string[],
  change: string | null,
): OutcomeQuality {
  return {
    rules_version: "dq-v1",
    window_seconds: 300,
    status: "MEASURED",
    launch_mode: comparable ? "STANDARD" : "MAYHEM",
    price_evidence: comparable ? "SUFFICIENT" : "INSUFFICIENT",
    comparable,
    exclusion_reasons: reasons,
    reference_price_quality: comparable ? "VERIFIED" : "VIRTUAL_ADJUSTED",
    end_price_quality: "VERIFIED",
    reference_real_quote_raw: "1",
    end_real_quote_raw: "2",
    price_change: change,
    note: "Synthetic outcome note.",
  };
}

function rankingRow(
  id: string,
  symbol: string,
  comparable: boolean,
  change: string,
) {
  return {
    ...outcomeQuality(
      comparable,
      comparable ? [] : ["MODE_MAYHEM", "REFERENCE_PRICE_VIRTUAL_ADJUSTED"],
      change,
    ),
    launch_id: id,
    mint: null,
    symbol,
  };
}

const OUTCOMES: OutcomeRanking = {
  now: NOW,
  window_seconds: 300,
  ranking: [rankingRow(LAUNCH_2, "SYNSTD", true, "0.5")],
  ranking_basis: "STANDARD launches with sufficient price evidence only",
  raw_observations: [
    rankingRow(LAUNCH_2, "SYNSTD", true, "0.5"),
    rankingRow(LAUNCH, "SYNMAY", false, "3"),
  ],
  raw_total: 2,
  statistics: {
    windows: 10,
    by_status: { MEASURED: 2, PENDING: 8 },
    measured: 2,
    comparable: 1,
    excluded: 1,
    by_mode: {
      STANDARD: {
        measured: 1,
        sufficient_price_evidence: DISTRIBUTION,
        insufficient_price_evidence: DISTRIBUTION,
      },
      MAYHEM: {
        measured: 1,
        sufficient_price_evidence: DISTRIBUTION,
        insufficient_price_evidence: DISTRIBUTION,
      },
      UNKNOWN: {
        measured: 0,
        sufficient_price_evidence: DISTRIBUTION,
        insufficient_price_evidence: DISTRIBUTION,
      },
    },
    exclusion_reasons: { MODE_MAYHEM: 1 },
  },
  note: "Observed curve price change; not a realisable trading result.",
};

const DETAIL: LaunchDetail & { time_sources?: TokenRow["time_sources"] } = {
  ...launch(),
  timeline: [],
  outcomes: [
    {
      window_seconds: 300,
      due_at: "2026-12-06T12:04:00Z",
      status: "MEASURED",
      measured_at: "2026-12-06T12:04:05Z",
      measurement: {
        reference_price: "1",
        end_price: "0.75",
        price_change: "-0.25",
        max_rise: null,
        max_drawdown: null,
        trades: null,
        buys: null,
        sells: null,
        distinct_traders: null,
        score_start: null,
        score_end: null,
        reasons: [],
      },
      quality: outcomeQuality(
        false,
        ["REFERENCE_PRICE_VIRTUAL_ADJUSTED"],
        "-0.25",
      ),
    },
    {
      window_seconds: 900,
      due_at: "2026-12-06T12:14:00Z",
      status: "INCOMPLETE_OBSERVATION",
      stored_status: "PENDING",
      derived: true,
      overdue: true,
      derived_reasons: ["OBSERVER_NOT_RUNNING_AT_DUE_TIME"],
      measured_at: null,
      measurement: null,
      quality: null,
    },
    {
      window_seconds: 1800,
      due_at: "2026-12-06T12:29:00Z",
      status: "PENDING",
      measured_at: null,
      measurement: null,
    },
  ],
  outcome_note: "Observed curve price change; not a realisable trading result.",
  trades: { count: 0, recent: [] },
  evidence: { first_signature: "SyntheticSignature111111111111111111111111" },
};

// --- rug intelligence -------------------------------------------------------------

const STREAM_RULES = new Set([
  "CURVE_NOT_DERIVED_FROM_MINT",
  "NEW_TOKEN_WITHOUT_BONDING_CURVE",
  "FOREIGN_POOL",
  "PROVIDER_SCHEMA_DEVIATION",
]);

const CATALOG_RULES: SignalRule[] = [
  ...Object.keys(RULE_TEXT).map((code) => ({
    code,
    scope: STREAM_RULES.has(code) ? ("STREAM" as const) : ("LAUNCH" as const),
    basis: "MEASURED",
    origin: `Synthetic English origin of ${code}`,
    limit: `Synthetic English limit of ${code}`,
    levels: `Synthetic English levels of ${code}`,
  })),
  {
    code: "SYNTHETIC_FUTURE_RULE",
    scope: "LAUNCH",
    basis: "DERIVED",
    origin: "Synthetic origin <i>plain</i>",
    limit: "Synthetic limit of a future rule",
    levels: "WATCH from 3",
  },
];

function rug(selection: Selection): RugReport {
  return {
    selection,
    rules_version: "rug-v1",
    levels: ["REVIEW", "WATCH", "CONTEXT"],
    thresholds: { HOLDER_TOP10_REVIEW: "0.5" },
    catalog: CATALOG_RULES,
    summary: {
      launches_assessed: 40,
      launches_review: 1,
      launches_watch_only: 2,
      launches_without_signal: 30,
      by_code: { HOLDER_CONCENTRATION: 1, MAYHEM_MODE: 8 },
      by_level: { REVIEW: 1, WATCH: 2, CONTEXT: 8 },
    },
    launches: { total: 60, items: [signalLaunch()] },
    stream: [
      {
        code: "CURVE_NOT_DERIVED_FROM_MINT",
        scope: "STREAM",
        basis: "MEASURED",
        origin: "x",
        limit: "x",
        levels: "x",
        level: "WATCH",
        count: 16,
        samples_kept: 1,
        samples: [
          {
            received_at: "2026-12-06T10:30:00Z",
            mint: MINT_2,
            symbol: "<script>alert(1)</script>",
            name: null,
            cause: "UNDETERMINED",
          },
        ],
      },
      {
        code: "PROVIDER_SCHEMA_DEVIATION",
        scope: "STREAM",
        basis: "MEASURED",
        origin: "x",
        limit: "x",
        levels: "x",
        level: "CONTEXT",
        count: 3,
        samples_kept: 0,
        samples: [],
        by_finding: { UNKNOWN_FIELD: { syntheticField: 3 } },
      },
    ],
    coverage: {
      holders_read: 0,
      mint_read: 5,
      launches: 40,
      wallet_funding: {
        available: false,
        reason: "WALLET_DATABASE_NOT_CONFIGURED",
      },
    },
    disclaimer:
      "Signals are observations for review, not a rug classification and not a probability.",
  };
}

// --- monitoring -----------------------------------------------------------------------

function coverage(run: RunInfo, recorded: boolean): RunCoverage {
  return {
    run,
    stop_reason: run.stop_reason,
    timeline: {
      phases: recorded
        ? {
            started_at: run.started_at,
            window_end_at: run.stopped_at,
            stopped_at: run.stopped_at,
          }
        : {},
      approved_seconds: recorded ? 3600 : null,
      local_drain_seconds: recorded ? 4.2 : null,
      local_drain_limit_seconds: recorded ? 30 : null,
      helius_requests_after_window: recorded ? 0 : null,
      helius_in_flight: recorded ? 0 : null,
      recorded,
      note: null,
    },
    launches: recorded ? 40 : 12,
    curve_reads: { total: 120, launches_without_read: 2, max_per_launch: 6 },
    holder_reads: { launches_read: 0, launches_not_read: 40 },
    finality: { FINALIZED: 38, DROPPED: 2 },
    creation_time_unknown: 40,
    gaps: [],
    reconnects: recorded ? 1 : null,
    provider_errors: {},
    passes: 120,
    diagnostics: {
      kept_by_class: {},
      dropped_by_class: {},
      bounds: null,
      recorded,
    },
    coverage_note: null,
  };
}

const REPLAY: Replay = {
  kind: "SIMULATION",
  available: true,
  policy_version: "synthetic-policy-v1",
  policy: { credit_window: 50 },
  launches: 40,
  simulated: {
    credits: 901,
    credits_per_hour: 901,
    curve_reads: 101,
    holder_reads: 11,
    passes: 120,
    due_windows_in_run: 50,
    due_windows_read_on_time: 48,
    degraded_passes: { WARM: 3 },
  },
  recorded: {
    credits_reserved: 120,
    requests: 100,
    by_method: { getMultipleAccounts: 100 },
    curve_reads: 120,
    holder_reads: 0,
    due_windows_in_run: 50,
    due_windows_measured: 45,
  },
  timeline: [
    {
      at: "2026-12-06T10:00:30Z",
      credits: 5,
      due: 1,
      hot: 2,
      warm: 3,
      cold: 0,
      holders: 0,
      degraded: [],
    },
    {
      at: "2026-12-06T10:01:00Z",
      credits: 9,
      due: 2,
      hot: 2,
      warm: 1,
      cold: 0,
      holders: 1,
      degraded: ["WARM"],
    },
  ],
  decisions: [],
  cost_basis: "Synthetic expected credits per method.",
  note: "Synthetic replay note.",
};

function monitoring(selection: Selection): MonitoringReport {
  return {
    selection,
    runs: scopedRuns(selection).map((run): MonitoringReport["runs"][number] =>
      run.finished
        ? {
            coverage: coverage(run, true),
            windows: {
              "300": { MEASURED_COMPARABLE: 4, DUE_AFTER_RUN: 6 },
            },
            replay: REPLAY,
          }
        : {
            coverage: coverage(run, false),
            windows: {},
            replay: {
              kind: "SIMULATION" as const,
              available: false,
              reason: "RUN_NOT_FINISHED",
            },
          },
    ),
    active_monitoring:
      "NONE: the cockpit starts no process and calls no provider.",
  };
}

// --- system & budget ----------------------------------------------------------------

function approval(): ApprovalView[] {
  return [
    {
      provider: "HELIUS_FREE",
      credits_limit: 500,
      requests_limit: 400,
      ws_messages_limit: null,
      ws_bytes_limit: null,
      reconnects_limit: null,
      usage: {
        requests: 100,
        http_attempts: 104,
        credits_reserved: 120,
        ws_messages: 0,
        ws_bytes: 0,
        reconnects: 0,
        by_method: { getMultipleAccounts: 90, getTransaction: 2 },
        exhausted: null,
      },
      credits: {
        reserved: 120,
        reserved_basis: "LEDGER_RESERVATION",
        expected: 92,
        expected_basis: "DOCUMENTED",
        billed: null,
        billed_basis: "NOT_CONFIRMED_BY_PROVIDER",
      },
    },
    {
      provider: "PUMPPORTAL_FREE",
      credits_limit: null,
      requests_limit: null,
      ws_messages_limit: 9000,
      ws_bytes_limit: null,
      reconnects_limit: 4,
      usage: {
        requests: 0,
        http_attempts: 0,
        credits_reserved: 0,
        ws_messages: 4321,
        ws_bytes: 0,
        reconnects: 1,
        by_method: {},
        exhausted: null,
      },
      credits: {
        reserved: 0,
        reserved_basis: "LEDGER_RESERVATION",
        expected: null,
        expected_basis: "UNKNOWN",
        billed: null,
        billed_basis: "NOT_CONFIRMED_BY_PROVIDER",
      },
    },
  ];
}

function budget(selection: Selection): BudgetReport {
  return {
    selection,
    provider_plan: {
      provider: "HELIUS_FREE",
      monthly_credits: 1000000,
      requests_per_second: 10,
      basis: "Synthetic plan basis.",
    },
    runs: scopedRuns(selection).map((run): BudgetReport["runs"][number] => ({
      run,
      approval: approval(),
      technical_guards: [
        {
          guard: "helius",
          applies_to: "HELIUS_FREE",
          limits: { max_rpc_requests: 3000, max_rpc_per_minute: 77 },
          counters: { rpc_requests: 100 },
          exhausted: null,
        },
        {
          guard: "pumpportal",
          applies_to: "PUMPPORTAL_FREE",
          limits: { max_ws_messages: 400000 },
          counters: { ws_messages: 4321 },
          exhausted: null,
        },
      ],
      run_guards: null,
    })),
    shared_periods: [
      {
        provider: "HELIUS_FREE",
        period: "DAY",
        period_start: "2026-12-06",
        credits_used: 120,
        credits_limit: 20000,
        requests: 100,
        requests_limit: null,
        shared: true,
      },
    ],
    reservation_model: [
      {
        method: "getMultipleAccounts",
        reserved: 1,
        expected: 1,
        expected_basis: "DOCUMENTED",
        conservative: false,
      },
      {
        method: "getTransaction",
        reserved: 10,
        expected: null,
        expected_basis: "DOCUMENTATION_CONFLICT",
        conservative: true,
      },
    ],
    reservation_decision: {
      getTransaction_reserved: 10,
      kept: true,
      why: "Synthetic reason.",
    },
    note: "Synthetic budget note.",
  };
}

// Labelled UI fixture: a synthetic planner simulation, not a provider bill.
function collectionPlan(selection: Selection, simulate = true): CollectionPlan {
  const coverage = {
    EARLY_OBSERVATION: 1,
    DUE_WINDOW: 0.9222,
    HOLDER_CAPTURE: 1,
    TRADE_ACTIVITY: 0.5833,
    WALLET_DEEPENING: 1,
  };
  const simulation = (scenario: string, stopped: string | null) => ({
    label: `SIMULATED:SYNTH-RUN-B:${scenario}`,
    basis: "SIMULATED" as const,
    policy: "evidence-planner-v1",
    launches: stopped ? 40 : 20,
    launches_recorded: 40,
    tasks: 260,
    requests: 780,
    reserved_credits: stopped ? 18000 : 5300,
    expected_credits_known_methods: 700,
    expected_unknown_calls: 55,
    peak_rps: 5,
    peak_concurrency: 2,
    peak_rate_window_credits: 2000,
    limits_held: true,
    stopped,
    coverage,
    agent_coverage: {},
    states: { DONE: 230 },
    note: "nothing was sent; figures are a simulation, never a provider bill",
  });
  return {
    selection,
    plan: "evidence-depth-collection-v1",
    enabled: false,
    authorized: false,
    approval_key: null,
    status: "PREPARED_DISABLED",
    goals_detail: {},
    scope: { followed_launches: 60, observation_minutes: 45 },
    cost_model: [
      {
        method: "getTransaction",
        reserved_credits: 10,
        expected_credits: 1,
        expected_basis: "PROVIDER_CONFIRMED",
      },
      {
        method: "getSignaturesForAddress",
        reserved_credits: 10,
        expected_credits: null,
        expected_basis: "DOCUMENTATION_CONFLICT",
      },
    ],
    cost_model_version: "helius-cost-model-v1",
    cost_calibration: {
      rules: "helius-cost-calibration-v1",
      status: "PREPARED_NOT_RUN",
      methods: {
        getTransaction: "NOT_VERIFIED",
        getSignaturesForAddress: "NOT_VERIFIED",
      },
      reservations_changed: false,
      note: "synthetic fixture",
    },
    limits: {
      helius: {
        max_reserved_credits: 18000,
        day_cap_reserved_credits: 20000,
        credit_rate_per_300s: 2000,
        max_rps: 5,
        max_concurrency: 2,
      },
      pumpportal: { max_messages: 10000, paid_methods_used: [] },
    },
    abort_conditions: ["HTTP 429 from Helius three times within 60 s"],
    required_migrations: [
      { database: "discovery", version: 4, description: "trade observations" },
    ],
    procedure: { backup: ["b"], activation: ["a"], deactivation: ["d"] },
    offline_evaluation: ["replay"],
    open_decisions: [
      {
        id: "TRADE_SOURCE",
        question: "Which trade source for TRADE_ACTIVITY?",
        options: ["A", "B"],
        risk: "A misses trades beyond the cap",
      },
    ],
    simulation: simulate
      ? [
          simulation("PROPOSED", null),
          simulation("PRESSURE_ALL_LAUNCHES", "STOPPED_BUDGET"),
        ]
      : [],
  };
}

// --- fetch double ---------------------------------------------------------------------

type Handler = (query: URLSearchParams) => unknown;
type Routes = Record<string, unknown>;

// Labelled UI fixture: a synthetic schema-4 depth collection for RUN_B.
const DEPTH_NONE = {
  available: false,
  schema_version: 3,
  reason:
    "NO_DEPTH_COLLECTION: this database is below schema 4 (LIVE02/LIVE03 recorded no trades, holder series or funding histories)",
};
const DEPTH_RUN = {
  available: true,
  schema_version: 4,
  database: "synthetic_depth_db",
  run_id: RUN_B,
  run_label: "SYNTH-RUN-B",
  followed: [
    {
      launch_id: LAUNCH,
      rank: 1,
      mint: MINT,
      symbol: "SYN",
      name: "Synthetic",
      detected_at: NOW,
      follow_until: NOW,
      buys: 7,
      sells: 3,
      windows: { COMPLETE: 2, INCOMPLETE: 1 },
      holder_reads: 4,
      creator_funding: "FUNDING_FOUND",
      funding_depth: 1,
    },
  ],
  tasks: {
    TRADE_ACTIVITY: { DONE: 2, PROVIDER_ERROR: 1 },
    HOLDER_CAPTURE: { DONE: 4 },
  },
  task_reasons: { "TRADE_ACTIVITY:PROVIDER_ERROR:RPC_-32015": 1 },
  task_cost: { requests: 30, reserved_credits: 120 },
  trades: { buys: 7, sells: 3 },
  windows: { COMPLETE: 2, INCOMPLETE: 1 },
  funding: { FUNDING_FOUND: 2 },
  claim: null,
  run_budget: [],
  note: "Reserved credits are a conservative reservation, not a bill.",
};
const DEPTH_LAUNCH = {
  available: true,
  schema_version: 4,
  rank: 1,
  detected_at: NOW,
  follow_until: NOW,
  trades: [],
  trades_shown_limit: 300,
  trades_truncated_in_view: false,
  windows: [
    {
      start: NOW,
      end: NOW,
      complete: false,
      trades: 2,
      buys: 2,
      sells: 0,
      unique_buyers: 2,
      price_change: "0.1",
      incomplete_reasons: ["TRANSACTION_REFUSED"],
      curve_unchanged: false,
    },
  ],
  holders: [
    {
      read_at: NOW,
      status: "DECODED",
      offset_seconds: 60,
      accounts_seen: 20,
      top1_share_excl_curve: "0.25",
      top10_share_excl_curve: "0.6",
      curve_held_share: "0.7",
      creator_among_top: null,
    },
  ],
  curve: [],
  funding: [],
  tasks: [],
  note: "synthetic",
};

function api(overrides: Routes = {}): Routes {
  const run = (query: URLSearchParams) => selectionFor(query.get("run"));
  const routes: Record<string, Handler | unknown> = {
    status: status("FIXTURE"),
    runs: CATALOG,
    overview: ((q) => overview(run(q))) as Handler,
    quality: ((q) => quality(run(q))) as Handler,
    rug: ((q) => rug(run(q))) as Handler,
    monitoring: ((q) => monitoring(run(q))) as Handler,
    "collection-plan": ((q) => collectionPlan(run(q))) as Handler,
    budget: ((q) => budget(run(q))) as Handler,
    launches: ((q) => page(run(q))) as Handler,
    outcomes: OUTCOMES,
    [`launches/${LAUNCH}`]: DETAIL,
    depth: ((q) =>
      q.get("run") === RUN_B ? DEPTH_RUN : DEPTH_NONE) as Handler,
    [`launches/${LAUNCH}/depth`]: DEPTH_LAUNCH,
  };
  return { ...routes, ...overrides };
}

function respond(table: Routes, failing: Record<string, number> = {}) {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = new URL(String(input), "http://cockpit.test");
    const path = url.pathname.replace(/^\/api\/solana\//, "");
    if (path in failing) return new Response("{}", { status: failing[path] });
    const run = url.searchParams.get("run");
    if (run !== null && ![RUN_A, RUN_B, "all"].includes(run))
      return new Response('{"detail":"Unknown run"}', { status: 404 });
    if (!(path in table)) return new Response("{}", { status: 404 });
    const body = table[path];
    const value =
      typeof body === "function" ? (body as Handler)(url.searchParams) : body;
    return new Response(JSON.stringify(value), { status: 200 });
  });
}

function show(
  area: ReactNode,
  options: {
    lauf?: string;
    pathname?: string;
    routes?: Routes;
    failing?: Record<string, number>;
  } = {},
) {
  nav.pathname = options.pathname ?? "/solana";
  nav.query = options.lauf ? `lauf=${options.lauf}` : "";
  const fetch = respond(options.routes ?? api(), options.failing);
  vi.stubGlobal("fetch", fetch);
  const view = render(<CockpitShell>{area}</CockpitShell>);
  const urls = () =>
    fetch.mock.calls.map(
      (call) => new URL(String(call[0]), "http://cockpit.test"),
    );
  return { fetch, urls, ...view };
}

function readOnly(fetch: ReturnType<typeof respond>) {
  expect(fetch.mock.calls.length).toBeGreaterThan(0);
  for (const [input, init] of fetch.mock.calls) {
    expect(init?.method ?? "GET").toBe("GET");
    expect(init?.body ?? null).toBeNull();
    expect(String(input).startsWith("/api/solana/")).toBe(true);
  }
}

function fact(scope: HTMLElement, term: string): string {
  const node = Array.from(scope.querySelectorAll("dt")).find(
    (item) => item.textContent === term,
  );
  if (!node) throw new Error(`Kein Eintrag ${term}`);
  return node.nextElementSibling?.textContent ?? "";
}

function figure(scope: HTMLElement, name: string) {
  const node = Array.from(
    scope.querySelectorAll<HTMLElement>(".ck-figure"),
  ).find(
    (item) => item.querySelector(".ck-figure-label")?.textContent === name,
  );
  if (!node) throw new Error(`Keine Kennzahl ${name}`);
  return {
    value: node.querySelector(".ck-figure-value")?.textContent ?? "",
    hint: node.querySelector(".ck-figure-hint")?.textContent ?? "",
    evidence: node.dataset.evidence,
  };
}

function tags(scope: HTMLElement): Record<string, string | undefined> {
  return Object.fromEntries(
    Array.from(scope.querySelectorAll<HTMLElement>(".ck-tag")).map((item) => [
      item.textContent ?? "",
      item.dataset.evidence,
    ]),
  );
}

function noMarkup(container: HTMLElement) {
  expect(container.querySelector("img, b, i, script, iframe")).toBeNull();
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  nav.replace.mockReset();
});

// --- data mode and failures ---------------------------------------------------------

describe("Datenmodus und Fehler", () => {
  it("kennzeichnet Fixture-Daten als Testdaten, nie als live", async () => {
    const { fetch } = show(<OverviewArea />);
    const banner = await screen.findByRole("status", {
      name: "Datenmodus: Testdaten",
    });
    expect(banner.textContent).toMatch(/Testdaten/);
    expect(banner.textContent).toMatch(/nicht live/);
    expect(
      screen.queryByRole("status", { name: "Datenmodus: live" }),
    ).toBeNull();
    expect(screen.queryByText(/Live-Beobachtung läuft/)).toBeNull();
    readOnly(fetch);
  });

  it("zeigt einen beendeten oder veralteten Lauf als keine Live-Verbindung", async () => {
    show(<OverviewArea />, {
      routes: api({ status: status("DISCONNECTED", "DURATION_REACHED") }),
    });
    const banner = await screen.findByRole("status", {
      name: "Datenmodus: keine Live-Verbindung",
    });
    expect(banner.textContent).toMatch(/Keine Live-Verbindung/);
    expect(banner.textContent).toMatch(/Laufzeit erreicht/);
    expect(screen.queryByText(/Live-Beobachtung läuft/)).toBeNull();
    cleanup();

    show(<OverviewArea />, {
      routes: api({ status: status("DISCONNECTED", "HEARTBEAT_STALE") }),
    });
    const stale = await screen.findByRole("status", {
      name: "Datenmodus: keine Live-Verbindung",
    });
    // A stale heartbeat is named as such, never as a finished run.
    expect(stale.textContent).toMatch(/Heartbeat veraltet/);
    expect(stale.textContent).not.toMatch(/Lauf beendet/);
  });

  it("zeigt bei mehreren Datenbanken jede mit Rolle und beendetem Lauf, nicht als live", async () => {
    const primary = status("DISCONNECTED", "DURATION_REACHED");
    const ended = {
      display_mode: "DISCONNECTED",
      data_mode: "LIVE_OBSERVE",
      connected: false,
      reason: "DURATION_REACHED",
    };
    show(<OverviewArea />, {
      routes: api({
        status: {
          ...primary,
          status_scope: "primary database solana_discovery_live02",
          databases: [
            {
              name: "solana_discovery_live02",
              role: "PRIMARY",
              schema_version: 3,
              newest_run: {
                run_id: "r2",
                mode: "LIVE_OBSERVE",
                started_at: "2026-12-11T10:00:00+00:00",
                stopped_at: "2026-12-11T11:00:00+00:00",
                stop_reason: "DURATION_REACHED",
              },
              connection: ended,
            },
            {
              name: "solana_discovery_live04",
              role: "EXTRA",
              schema_version: 4,
              newest_run: {
                run_id: "r4",
                mode: "LIVE_OBSERVE",
                started_at: "2026-12-12T20:38:10+00:00",
                stopped_at: "2026-12-12T21:54:10+00:00",
                stop_reason: "DURATION_REACHED",
              },
              connection: ended,
            },
          ],
          observer_now: {
            state: "NO_ACTIVE_OBSERVER",
            databases: [],
            basis: "heartbeat",
          },
        },
      }),
    });
    const banner = await screen.findByRole("status", {
      name: "Datenmodus: keine Live-Verbindung",
    });
    const list = within(banner).getByRole("list", {
      name: "Beobachtungsdatenbanken",
    });
    const items = within(list).getAllByRole("listitem");
    expect(items.map((item) => item.textContent)).toEqual([
      expect.stringMatching(
        /solana_discovery_live02.*Primär.*Schema 3.*letzter Lauf beendet/,
      ),
      expect.stringMatching(
        /solana_discovery_live04.*Zusätzlich.*Schema 4.*letzter Lauf beendet/,
      ),
    ]);
    expect(screen.queryByText(/Live-Beobachtung läuft/)).toBeNull();
  });

  it("sagt bei Schnittstellenfehlern keine Verbindung und zeigt keine Ersatzwerte", async () => {
    const { container } = show(<OverviewArea />, {
      failing: { status: 503, runs: 503, overview: 503 },
    });
    const banner = await screen.findByRole("status", {
      name: "Datenmodus: keine Verbindung",
    });
    expect(banner.textContent).toMatch(/Keine Verbindung/);
    expect(banner.textContent).toMatch(/HTTP 503/);
    const alerts = await screen.findAllByRole("alert");
    const text = alerts.map((item) => item.textContent).join(" ");
    expect(text).toMatch(/Läufe nicht lesbar.*HTTP 503.*keine Ersatzwerte/);
    expect(text).toMatch(
      /Übersicht konnte nicht gelesen werden.*HTTP 503.*keine Ersatzwerte/,
    );
    expect(container.querySelector(".ck-figure")).toBeNull();
    expect(screen.queryByText("Launches im Lauf")).toBeNull();
    // Without a catalog the picker offers no run besides the defaults.
    const picker = screen.getByRole("combobox", { name: "Lauf" });
    expect(within(picker).getAllByRole("option")).toHaveLength(2);
  });
});

// --- run picker ----------------------------------------------------------------------

describe("Lauf-Wähler", () => {
  it("listet die Läufe aus runs und schreibt die Auswahl als lauf", async () => {
    show(<OverviewArea />, { pathname: "/solana/rug" });
    const picker = screen.getByRole("combobox", { name: "Lauf" });
    await waitFor(() =>
      expect(within(picker).getAllByRole("option")).toHaveLength(4),
    );
    expect(
      within(picker)
        .getAllByRole("option")
        .map((item) => item.textContent),
    ).toEqual([
      "Neuester Lauf (SYNTH-RUN-B)",
      runOptionLabel(CATALOG.runs[0]),
      runOptionLabel(CATALOG.runs[1]),
      "Alle Läufe (Werte gemischt)",
    ]);
    fireEvent.change(picker, { target: { value: RUN_A } });
    expect(nav.replace).toHaveBeenLastCalledWith(`/solana/rug?lauf=${RUN_A}`);
    fireEvent.change(picker, { target: { value: "all" } });
    expect(nav.replace).toHaveBeenLastCalledWith("/solana/rug?lauf=all");
  });

  it("entfernt lauf für den neuesten Lauf und behält andere Parameter", async () => {
    nav.query = "";
    show(<OverviewArea />, { lauf: RUN_A });
    nav.query = `lauf=${RUN_A}&ansicht=1`;
    const picker = screen.getByRole("combobox", { name: "Lauf" });
    await waitFor(() =>
      expect((picker as HTMLSelectElement).value).toBe(RUN_A),
    );
    fireEvent.change(picker, { target: { value: "" } });
    expect(nav.replace).toHaveBeenLastCalledWith("/solana?ansicht=1");
  });

  it("hängt run= an jede Bereichsanfrage und lauf= an jede Navigation", async () => {
    const { urls, fetch } = show(
      <>
        <OverviewArea />
        <TokenArea />
        <RugArea />
        <MonitoringArea />
        <SystemArea />
      </>,
      { lauf: RUN_A },
    );
    await screen.findByRole("region", { name: "Beobachtungsstatus" });
    await screen.findByRole("region", { name: "Signale im Lauf" });
    await screen.findByRole("region", { name: "Launches im Überblick" });
    await screen.findByRole("region", { name: "Lauf SYNTH-RUN-A" });
    await screen.findByRole("region", { name: "Approval SYNTH-RUN-A" });
    await screen.findByRole("table", { name: "Launches des gewählten Laufs" });
    await screen.findByRole("region", { name: "Outcomes" });
    const areaReads = urls().filter(
      (url) =>
        !["/api/solana/runs", "/api/solana/status"].includes(url.pathname),
    );
    expect(new Set(areaReads.map((url) => url.pathname))).toEqual(
      new Set([
        "/api/solana/overview",
        "/api/solana/launches",
        "/api/solana/quality",
        "/api/solana/outcomes",
        "/api/solana/rug",
        "/api/solana/monitoring",
        "/api/solana/collection-plan",
        "/api/solana/budget",
        "/api/solana/depth",
      ]),
    );
    for (const url of areaReads)
      expect(url.searchParams.get("run"), url.href).toBe(RUN_A);
    for (const url of urls().filter((item) =>
      ["/api/solana/runs", "/api/solana/status"].includes(item.pathname),
    ))
      expect(url.search).toBe("");
    const nav_ = screen.getByRole("navigation", {
      name: "Solana-Bereiche",
    });
    for (const link of within(nav_).getAllByRole("link"))
      expect(link.getAttribute("href")).toMatch(
        new RegExp(`\\?lauf=${RUN_A}$`),
      );
    readOnly(fetch);
  });

  it("ignoriert einen ungültigen lauf und sendet nie run=foo", async () => {
    const { urls } = show(<OverviewArea />, { lauf: "foo" });
    await screen.findByRole("region", { name: "Beobachtungsstatus" });
    for (const url of urls()) expect(url.searchParams.get("run")).toBeNull();
    expect(
      (screen.getByRole("combobox", { name: "Lauf" }) as HTMLSelectElement)
        .value,
    ).toBe("");
  });

  it("warnt bei run=all, dass Werte gemischt sind", async () => {
    const { urls } = show(
      <>
        <OverviewArea />
        <TokenArea />
      </>,
      { lauf: "all" },
    );
    await screen.findByRole("region", { name: "Beobachtungsstatus" });
    const notes = await screen.findAllByRole("note");
    const mixed = notes.filter((item) =>
      /Alle Läufe zusammen/.test(item.textContent ?? ""),
    );
    expect(mixed.length).toBeGreaterThanOrEqual(2);
    expect(mixed[0].textContent).toMatch(/Werte verschiedener Läufe/);
    expect(
      urls()
        .find((url) => url.pathname === "/api/solana/overview")
        ?.searchParams.get("run"),
    ).toBe("all");
    // In a mixed list every launch names its run.
    const table = await screen.findByRole("table", {
      name: "Launches des gewählten Laufs",
    });
    expect(table.textContent).toMatch(/· SYNTH-RUN-B/);
    expect(table.textContent).toMatch(/· SYNTH-RUN-A/);
  });

  it("zeigt für einen unbekannten Lauf (404) den Fehlerzustand ohne Werte", async () => {
    const { container } = show(
      <>
        <OverviewArea />
        <RugArea />
      </>,
      { lauf: RUN_UNKNOWN },
    );
    await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
    const text = screen
      .getAllByRole("alert")
      .map((item) => item.textContent)
      .join(" ");
    expect(text).toMatch(/Übersicht konnte nicht gelesen werden.*HTTP 404/);
    expect(text).toMatch(
      /Rug Intelligence konnte nicht gelesen werden.*HTTP 404/,
    );
    expect(container.querySelector(".ck-figure")).toBeNull();
  });
});

// --- overview ------------------------------------------------------------------------

describe("Übersicht", () => {
  it("zeigt keine Provider-Zähler als Kennzahl und hält Credits auseinander", async () => {
    show(<OverviewArea />, { lauf: RUN_B });
    const status_ = await screen.findByRole("region", {
      name: "Beobachtungsstatus",
    });
    const labels = Array.from(status_.querySelectorAll(".ck-figure-label")).map(
      (item) => item.textContent,
    );
    expect(labels).toEqual([
      "Launches im Lauf",
      "Kurve vollständig",
      "Migrationen zugeordnet",
      "Launches zur Prüfung",
    ]);
    for (const text of labels)
      expect(text).not.toMatch(/Credit|Anfrage|Request|RPC|Nachricht|Versuch/);
    for (const heading of screen.getAllByRole("heading"))
      expect(heading.textContent).not.toMatch(
        /Credit|Anfrage|Request|RPC|Nachricht/,
      );
    expect(status_.textContent).toMatch(/fragt keinen Provider ab/);
    const budgetLine = screen.getByRole("region", {
      name: "Budget dieses Laufs",
    });
    expect(fact(budgetLine, "SYNTH-RUN-B: Credits")).toBe(
      "120 reserviert von 500 genehmigt, Abrechnung nicht vom Provider bestätigt",
    );
    expect(within(budgetLine).getByRole("link").getAttribute("href")).toBe(
      `/solana/system?lauf=${RUN_B}`,
    );
  });

  it("zeigt Fehlendes als unbekannt, nie als 0", async () => {
    show(<OverviewArea />);
    const status_ = await screen.findByRole("region", {
      name: "Beobachtungsstatus",
    });
    expect(figure(status_, "Migrationen zugeordnet")).toMatchObject({
      value: "unbekannt",
      evidence: "missing",
    });
    expect(figure(status_, "Launches im Lauf").value).toBe("40");
    const modes = screen.getByRole("region", {
      name: "Launch-Modi und Zeitquellen",
    });
    expect(modes.textContent).toMatch(
      /Erstellungszeit unbekannt bei 40 von 40 Launches/,
    );
    expect(modes.textContent).toMatch(/Obergrenze, nie als Erstellungszeit/);
    expect(modes.textContent).toMatch(/Mayhem ist ein Programmmodus/);
  });

  it("ordnet DQ-Wertklassen ihren Evidenzklassen zu, inkl. ausstehend und fehlend", async () => {
    show(<OverviewArea />);
    const region = await screen.findByRole("region", {
      name: "Datenabdeckung der Messfenster",
    });
    expect(tags(region)).toMatchObject({
      Gemessen: "measured",
      "Nicht vergleichbar": "excluded",
      "Gemessen, ohne DQ-Eintrag": "excluded",
      Ausstehend: "pending",
      Fehlend: "missing",
      "Ohne Messung abgeschlossen": "context",
      // A historical run without stored DQ records is marked as such.
      "Historisch, ohne DQ-Einträge": "derived",
    });
    expect(region.textContent).toMatch(/29 Outcome-Messfenster/);
  });

  it("nennt Auffälligkeiten als Hinweise ohne Mayhem und ohne Markup", async () => {
    const { container } = show(<OverviewArea />);
    const region = await screen.findByRole("region", {
      name: "Relevante Auffälligkeiten",
    });
    expect(region.textContent).toMatch(/keine Rug-Klassifizierung/);
    expect(region.textContent).toMatch(/keine\s+Wahrscheinlichkeit/);
    expect(region.textContent).toMatch(/Konzentrierte Halter/);
    expect(region.textContent).toMatch(/Beobachteter Kurseinbruch/);
    expect(region.textContent).not.toMatch(/Mayhem/);
    expect(within(region).getByText("<b>SYNA</b>")).toBeTruthy();
    noMarkup(container);
  });
});

// --- token discovery -----------------------------------------------------------------

describe("Token Discovery", () => {
  it("listet Launches und zeigt UNKNOWN als unbekannt, nie als 0", async () => {
    const { container } = show(<TokenArea />);
    const table = await screen.findByRole("table", {
      name: "Launches des gewählten Laufs",
    });
    const row = within(table)
      .getByRole("button", { name: "Details zu <b>SYNA</b>" })
      .closest("tr")!;
    const cells = Array.from(row.querySelectorAll("td")).map(
      (cell) => cell.textContent,
    );
    // Columns: token, phase and mode, price quality, created, finality.
    expect(cells[1]).toBe("Bonding CurveUnbekannt");
    expect(cells[2]).toBe("Unbekannt");
    expect(cells[3]).toBe("unbekanntspätestens 12:59:00");
    expect(cells[4]).toBe("Nicht geprüft");
    expect(row.textContent).not.toMatch(/\b0\b/);
    const measured = within(table).getByText("SYNB").closest("tr")!;
    expect(measured.querySelectorAll("td")[3].textContent).toBe("12:50:00");
    expect(tags(measured)).toMatchObject({
      Standard: "measured",
      Verifiziert: "measured",
      "12:50:00": "measured",
    });
    // The receive time held in created_at is never shown as the creation.
    expect(container.textContent).not.toMatch(/12:58:58/);
    noMarkup(container);
  });

  it("zeigt Launch-Kennzahlen aus abgeleiteten Werten, wenn DQ-Einträge fehlen", async () => {
    show(<TokenArea />);
    const region = await screen.findByRole("region", {
      name: "Launches im Überblick",
    });
    expect(figure(region, "Standard-Modus")).toMatchObject({
      value: "30",
      evidence: "derived",
    });
    expect(figure(region, "Mayhem-Modus").hint).toMatch(/kein Betrugshinweis/);
    expect(figure(region, "Preis verifiziert").value).toBe("21");
    expect(region.textContent).toMatch(
      /keine gespeicherten DQ-Einträge.*beim Lesen abgeleitet/,
    );
  });

  it("öffnet ein Detail mit Messfenstern, abgeleiteten Outcomes und Sicherheitshinweis", async () => {
    const { container } = show(<TokenArea />);
    fireEvent.click(
      await screen.findByRole("button", { name: "Details zu <b>SYNA</b>" }),
    );
    const detail = screen.getByRole("region", { name: "Token-Detail" });
    const windows = await within(detail).findByRole("table", {
      name: "Outcome-Messfenster des Launches",
    });
    expect(fact(detail, "Erstellt")).toBe(
      "unbekannt, spätestens 06.12.2026, 12:59:00",
    );
    expect(fact(detail, "Erstmals beobachtet")).toBe("06.12.2026, 12:59:00");
    expect(fact(detail, "Preis")).toBe("unbekannt");
    expect(fact(detail, "Liquidität (echte Reserven)")).toBe("unbekannt");
    expect(fact(detail, "On-Chain bestätigt")).toBe("nein oder unbekannt");
    expect(fact(detail, "Sicherheit")).toBe("nicht bewertet; kein Handelspfad");
    const rows = within(windows).getAllByRole("row").slice(1);
    expect(rows.map((row) => row.querySelector("td")?.textContent)).toEqual([
      "5 min",
      "15 min",
      "30 min",
    ]);
    expect(rows[0].textContent).toMatch(
      /nein: Referenzpreis virtuell bereinigt/,
    );
    expect(rows[0].textContent).toMatch(/[-−]25 %/);
    expect(tags(rows[1])).toEqual({
      "Beobachtung unvollständig (abgeleitet)": "derived",
    });
    expect(rows[1].textContent).toMatch(/kein DQ-Eintrag/);
    expect(tags(rows[2])).toEqual({ Ausstehend: "pending" });
    expect(rows[2].textContent).toMatch(/unbekannt$/);
    expect(detail.textContent).toMatch(/kein realisierbares Handelsergebnis/);
    // Provider text: plain and bounded, never markup.
    expect(within(detail).getByText("<b>SYNA</b>")).toBeTruthy();
    expect(detail.textContent).toContain(`${LONG_NAME.slice(0, 48)}…`);
    expect(detail.textContent).not.toMatch(/12:58:58/);
    noMarkup(container);
  });

  it("filtert, sortiert, sucht und blättert nur über GET-Parameter", async () => {
    const { urls, fetch } = show(<TokenArea />, { lauf: RUN_A });
    const region = await screen.findByRole("region", { name: "Launches" });
    await within(region).findByRole("table");
    fireEvent.change(screen.getByLabelText("Sortierung"), {
      target: { value: "score" },
    });
    fireEvent.change(screen.getByLabelText("Phase"), {
      target: { value: "MIGRATED" },
    });
    fireEvent.change(screen.getByLabelText("Launch-Modus"), {
      target: { value: "MAYHEM" },
    });
    fireEvent.change(screen.getByLabelText("Preisqualität"), {
      target: { value: "VERIFIED" },
    });
    fireEvent.change(screen.getByLabelText("Suche (Symbol, Name, Mint)"), {
      target: { value: "Syn<b>" },
    });
    const filtered = `/api/solana/launches?sort=score&limit=50&offset=0&run=${RUN_A}&phase=MIGRATED&mode=MAYHEM&price_quality=VERIFIED&search=Synb`;
    await waitFor(() =>
      expect(urls().map((url) => url.pathname + url.search)).toContain(
        filtered,
      ),
    );
    fireEvent.click(
      await within(region).findByRole("button", { name: "Weiter" }),
    );
    await waitFor(() =>
      expect(urls().map((url) => url.pathname + url.search)).toContain(
        filtered.replace("offset=0", "offset=50"),
      ),
    );
    // The raw, unclean search text never reaches the API.
    for (const url of urls()) expect(url.href).not.toMatch(/%3C|</);
    fireEvent.change(screen.getByLabelText("Messfenster"), {
      target: { value: "900" },
    });
    await waitFor(() =>
      expect(urls().map((url) => url.pathname + url.search)).toContain(
        `/api/solana/outcomes?window_seconds=900&limit=50&run=${RUN_A}`,
      ),
    );
    readOnly(fetch);
  });

  it("trennt das vergleichbare Ranking von allen Messungen mit Ausschlussgründen", async () => {
    show(<TokenArea />);
    const ranking = await screen.findByRole("table", {
      name: "Vergleichbare Outcomes, nach Kursänderung",
    });
    expect(ranking.textContent).toContain("SYNSTD");
    expect(ranking.textContent).not.toContain("SYNMAY");
    const raw = screen.getByRole("table", {
      name: "Alle gemessenen Fenster mit Vergleichbarkeit",
    });
    const excluded = within(raw).getByText("SYNMAY").closest("tr")!;
    expect(excluded.textContent).toMatch(
      /nein.*Mayhem-Modus, Referenzpreis virtuell bereinigt/,
    );
    expect(tags(excluded)).toMatchObject({ nein: "excluded" });
    const outcomes = screen.getByRole("region", { name: "Outcomes" });
    expect(figure(outcomes, "Gemessen, vergleichbar").value).toBe("1");
    expect(figure(outcomes, "Gemessen, nicht vergleichbar").value).toBe("1");
    expect(figure(outcomes, "Nicht gemessen").value).toBe("8");
    expect(outcomes.textContent).toMatch(
      /kein realisierbares\s+Handelsergebnis/,
    );
  });
});

// --- rug intelligence ---------------------------------------------------------------

describe("Rug Intelligence", () => {
  it("zeigt Herkunft, Stufen und Aussagegrenze jeder Regel auf Deutsch", async () => {
    const { container } = show(<RugArea />);
    const table = await screen.findByRole("table", {
      name: "Regeln der Rug Intelligence",
    });
    const rows = Array.from(table.querySelectorAll("tbody tr"));
    expect(rows).toHaveLength(CATALOG_RULES.length);
    CATALOG_RULES.forEach((rule, index) => {
      const text = rows[index].textContent ?? "";
      const known = RULE_TEXT[rule.code];
      expect(text, rule.code).toContain(signalTitle(rule.code));
      if (known) {
        expect(text, rule.code).toContain(known.origin);
        expect(text, rule.code).toContain(known.levels);
        expect(text, rule.code).toContain(known.limit);
        expect(text, rule.code).not.toMatch(/Synthetic English/);
      } else {
        expect(text).toContain("Synthetic origin <i>plain</i>");
        expect(text).toContain("WATCH from 3");
      }
    });
    const mayhem =
      rows[CATALOG_RULES.findIndex((r) => r.code === "MAYHEM_MODE")];
    expect(mayhem.querySelectorAll("td")[3].textContent).toBe("Kontext");
    noMarkup(container);
  });

  it("sagt Hinweise, keine Urteile, zeigt Mayhem nur als Kontext und keinen Risiko-Score", async () => {
    const { container } = show(<RugArea />);
    const list = await screen.findByRole("region", {
      name: "Launches mit Signalen",
    });
    const banner = screen
      .getAllByRole("note")
      .find((item) => /Hinweise, keine Urteile/.test(item.textContent ?? ""));
    expect(banner?.textContent).toMatch(/keine Wahrscheinlichkeit/);
    expect(banner?.textContent).toMatch(/Mayhem-Modus.*kein\s+Betrugsnachweis/);
    const mayhem = within(list)
      .getAllByText("Mayhem-Modus")
      .map((node) => node.closest("li")!);
    expect(mayhem.length).toBeGreaterThan(0);
    for (const item of mayhem)
      expect(item.querySelector(".ck-tag")?.textContent).toBe("Kontext");
    const review = within(list)
      .getByText("Konzentrierte Halter")
      .closest("li")!;
    expect(review.querySelector(".ck-tag")?.textContent).toBe("Prüfen");
    expect(review.textContent).toMatch(/Aussagegrenze: /);
    expect(review.textContent).toContain(RULE_TEXT.HOLDER_CONCENTRATION.limit);
    // No probability, risk score or percentage attached to a launch.
    for (const header of list.querySelectorAll("li.ck-signal > header"))
      expect(header.textContent).not.toMatch(/%|Score|Risiko|Wahrscheinlich/);
    for (const value of container.querySelectorAll(".ck-figure-value"))
      expect(value.textContent).not.toMatch(/%/);
    expect(container.textContent).not.toMatch(
      /Wahrscheinlichkeit\s*[:=]?\s*\d|Risiko-?Score|risk score|probability/i,
    );
    const summary = screen.getByRole("region", { name: "Signale im Lauf" });
    expect(figure(summary, "Ohne Signal").hint).toMatch(/nicht unbedenklich/);
    expect(summary.textContent).toMatch(
      /Funding-Signale nicht verfügbar.*bleiben unbekannt/,
    );
  });

  it("zeigt abgelehnte Provider-Meldungen als begrenzten Klartext", async () => {
    const { container } = show(<RugArea />);
    const stream = await screen.findByRole("table", {
      name: "Stream-Signale des Laufs",
    });
    expect(stream.textContent).toMatch(/Kurve nicht aus Mint ableitbar/);
    expect(stream.textContent).toContain(
      RULE_TEXT.CURVE_NOT_DERIVED_FROM_MINT.limit,
    );
    const samples = screen.getByRole("table", {
      name: "Proben abgelehnter Meldungen",
    });
    // Bounded to 24 characters, shown as text.
    expect(samples.textContent).toContain("<script>alert(1)</script…");
    expect(samples.textContent).toMatch(/nicht bestimmt/);
    expect(
      screen.getByText("UNKNOWN_FIELD: syntheticField").nextElementSibling
        ?.textContent,
    ).toBe("3");
    noMarkup(container);
  });

  it("filtert nach Stufe und blättert nur über GET-Parameter", async () => {
    const { urls, fetch } = show(<RugArea />, { lauf: RUN_A });
    await screen.findByRole("region", { name: "Launches mit Signalen" });
    fireEvent.change(screen.getByLabelText("Stufe"), {
      target: { value: "REVIEW" },
    });
    const first = `/api/solana/rug?limit=25&offset=0&level=REVIEW&run=${RUN_A}`;
    await waitFor(() =>
      expect(urls().map((url) => url.pathname + url.search)).toContain(first),
    );
    const list = await screen.findByRole("region", {
      name: "Launches mit Signalen",
    });
    fireEvent.click(within(list).getByRole("button", { name: "Weiter" }));
    await waitFor(() =>
      expect(urls().map((url) => url.pathname + url.search)).toContain(
        first.replace("offset=0", "offset=25"),
      ),
    );
    expect(
      (await screen.findByRole("region", { name: "Launches mit Signalen" }))
        .textContent,
    ).toMatch(/26–50 von 60/);
    readOnly(fetch);
  });
});

// --- monitoring ----------------------------------------------------------------------

describe("Monitoring", () => {
  it("zeigt die nächste Erhebung als deaktiviert und die Zahlen als Simulation", async () => {
    const { fetch } = show(<MonitoringArea />, { lauf: RUN_B });
    const plan = await screen.findByRole("region", {
      name: "Nächste Datenerhebung (vorbereitet)",
    });
    expect(plan.textContent).toMatch(/Deaktiviert, nicht genehmigt\./);
    expect(plan.textContent).toMatch(/keine Provider-Abrechnung/);
    expect(plan.textContent).toMatch(/18\.000 \(Tagesgrenze 20\.000\)/);
    const table = within(plan).getByRole("table", {
      name: "Simulierte Abdeckung und Grenzen je Szenario",
    });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toMatch(/SYNTH-RUN-B:PROPOSED/);
    expect(rows[0].textContent).toMatch(/Grenzen gehalten/);
    expect(rows[0].textContent).toMatch(/58,3 %/);
    expect(rows[1].textContent).toMatch(/20 von 40|40 von 40/);
    expect(within(plan).queryByRole("button", { name: /start/i })).toBeNull();
    expect(fact(plan, "Kostenmodell")).toBe("helius-cost-model-v1");
    expect(fact(plan, "Kalibrierung je Methode")).toMatch(/getTransaction/);
    expect(fact(plan, "Reservierungen geändert")).toBe("nein");
    readOnly(fetch);
  });

  it("sagt ohne echte Launches, dass keine Simulation vorliegt", async () => {
    show(<MonitoringArea />, {
      lauf: RUN_A,
      routes: api({
        "collection-plan": ((q: URLSearchParams) =>
          collectionPlan(selectionFor(q.get("run")), false)) as Handler,
      }),
    });
    const plan = await screen.findByRole("region", {
      name: "Nächste Datenerhebung (vorbereitet)",
    });
    expect(plan.textContent).toMatch(/Keine Simulation/);
  });

  it("sagt Kein aktives Monitoring und kennzeichnet den Replay als Simulation", async () => {
    show(<MonitoringArea />, { lauf: RUN_B });
    const run = await screen.findByRole("region", {
      name: "Lauf SYNTH-RUN-B",
    });
    const notes = screen.getAllByRole("note").map((item) => item.textContent);
    expect(
      notes.some((text) => /Kein aktives Monitoring\./.test(text ?? "")),
    ).toBe(true);
    expect(
      notes.some((text) => /Simulation, keine Messung\./.test(text ?? "")),
    ).toBe(true);
    expect(figure(run, "Provider-Anfragen nach Fenster")).toMatchObject({
      value: "0",
      evidence: "measured",
    });
    const compare = screen.getByRole("table", {
      name: "Simulation im Vergleich zur Aufzeichnung",
    });
    const credits = within(compare)
      .getByText(/^Credits/)
      .closest("tr")!;
    expect(
      Array.from(credits.querySelectorAll("td")).map(
        (cell) => cell.textContent,
      ),
    ).toEqual(["Credits (erwartet bzw. reserviert)", "901", "120"]);
  });

  it("sagt bei älteren oder laufenden Läufen, was nicht verfügbar ist", async () => {
    show(<MonitoringArea />, { lauf: RUN_A });
    const run = await screen.findByRole("region", {
      name: "Lauf SYNTH-RUN-A",
    });
    expect(figure(run, "Provider-Anfragen nach Fenster")).toMatchObject({
      value: "unbekannt",
      evidence: "missing",
    });
    expect(
      screen.getByText(/keine Zeitleiste aufgezeichnet \(älterer Observer\)/),
    ).toBeTruthy();
    expect(screen.getByText(/keine Diagnoseproben gespeichert/)).toBeTruthy();
    expect(
      screen.getByText(/Simulation nur für beendete Läufe verfügbar/)
        .textContent,
    ).toMatch(/RUN_NOT_FINISHED/);
    const diag = screen.getByRole("region", {
      name: "Diagnostik und Datenstrom",
    });
    expect(fact(diag, "Reconnects")).toBe("unbekannt");
    expect(screen.getByText("Keine Messfenster für diesen Lauf.")).toBeTruthy();
  });
});

// --- system & budget ----------------------------------------------------------------

describe("System & Budget", () => {
  it("zeigt Approval-Grenzen getrennt von technischen Schutzgrenzen", async () => {
    show(<SystemArea />, { lauf: RUN_B });
    const approval_ = await screen.findByRole("region", {
      name: "Approval SYNTH-RUN-B",
    });
    const guards = screen.getByRole("region", {
      name: "Technische Schutzgrenzen SYNTH-RUN-B",
    });
    expect(figure(approval_, "Credits reserviert / genehmigt").value).toBe(
      "120 / 500",
    );
    expect(approval_.textContent).toMatch(/verbindliche Grenze/);
    expect(approval_.textContent).not.toMatch(/3\.000|RPC-Anfragen pro Minute/);
    const heliusGuards = within(guards).getByRole("table", {
      name: "Schutzgrenzen helius",
    });
    expect(heliusGuards.textContent).toMatch(/RPC-Anfragen3\.000/);
    expect(heliusGuards.textContent).toMatch(/RPC-Anfragen pro Minute77/);
    expect(guards.textContent).toMatch(/nicht das genehmigte Budget/);
    expect(guards.textContent).not.toMatch(/120 \/ 500|Credits reserviert/);
  });

  it("hält erwartete, reservierte und abgerechnete Credits auseinander", async () => {
    show(<SystemArea />);
    const approval_ = await screen.findByRole("region", {
      name: "Approval SYNTH-RUN-B",
    });
    expect(figure(approval_, "Credits erwartet")).toMatchObject({
      value: "92",
      evidence: "derived",
    });
    expect(figure(approval_, "Credits abgerechnet")).toMatchObject({
      value: "nicht bestätigt",
      evidence: "missing",
    });
    expect(figure(approval_, "Credits abgerechnet").hint).toMatch(
      /kein Provider-Nachweis/,
    );
    expect(fact(approval_, "Reserviert")).toBe("120 (Ledger-Reservierung)");
    expect(fact(approval_, "Erwartet")).toBe("92 (Laut Dokumentation)");
    expect(fact(approval_, "Abgerechnet")).toBe("nicht vom Provider bestätigt");
    expect(fact(approval_, "Quelle")).toBe("keine");
  });

  it("nennt die getTransaction-Reservierung und zeigt unbekannte Erwartung als unbekannt", async () => {
    show(<SystemArea />);
    const plan = await screen.findByRole("region", {
      name: "Provider und Kostenmodell",
    });
    expect(plan.textContent).toMatch(
      /getTransaction bleibt mit\s*10\s*Credits\s*reserviert/,
    );
    const model = within(plan).getByRole("table", {
      name: "Reservierungsmodell je Methode",
    });
    const row = within(model).getByText("getTransaction").closest("tr")!;
    expect(
      Array.from(row.querySelectorAll("td")).map((cell) => cell.textContent),
    ).toEqual([
      "getTransaction",
      "10",
      "unbekannt",
      "Dokumentation widersprüchlich",
    ]);
    const periods = screen.getByRole("region", {
      name: "Gemeinsame Perioden (Tag und Monat)",
    });
    expect(periods.textContent).toMatch(/nie\s+einen einzelnen Lauf/);
    expect(periods.textContent).toMatch(/Tag 06\.12\.2026/);
  });
});

// --- read-only ------------------------------------------------------------------------

describe("Nur lesend", () => {
  it("hat in keinem Bereich eine Handels-, Freigabe- oder Signatur-Bedienung", async () => {
    const { container, fetch } = show(
      <>
        <OverviewArea />
        <TokenArea />
        <RugArea />
        <MonitoringArea />
        <SystemArea />
      </>,
    );
    await screen.findByRole("region", { name: "Beobachtungsstatus" });
    await screen.findByRole("region", { name: "Signale im Lauf" });
    await screen.findByRole("region", { name: "Lauf SYNTH-RUN-B" });
    await screen.findByRole("region", { name: "Approval SYNTH-RUN-B" });
    fireEvent.click(
      await screen.findByRole("button", { name: "Details zu <b>SYNA</b>" }),
    );
    await screen.findByRole("table", {
      name: "Outcome-Messfenster des Launches",
    });
    for (const details of container.querySelectorAll("details"))
      details.open = true;
    // The product sidebar is navigation only: plain links to pages or
    // dashboard sections, no button, no form, nothing that acts.
    const sidebar = screen.getByRole("navigation", { name: "Hauptnavigation" });
    expect(within(sidebar).queryAllByRole("button")).toEqual([]);
    for (const link of within(sidebar).getAllByRole("link"))
      expect(link.getAttribute("href")).toMatch(
        /^\/(#[a-z]+|[a-z]*|solana\/(paper-trading|intelligence))$/,
      );
    // Everything else of the Solana areas: header, area tabs and content.
    const area = container.querySelector(".ck") as HTMLElement;
    const controls = [
      ...within(area).getAllByRole("button"),
      ...within(area).getAllByRole("link"),
      ...within(area).getAllByRole("option"),
      ...Array.from(area.querySelectorAll("input, summary")),
    ];
    expect(controls.length).toBeGreaterThan(10);
    for (const control of controls) {
      const text = [
        control.textContent,
        control.getAttribute("aria-label"),
        control.getAttribute("value"),
        control.getAttribute("title"),
      ].join(" ");
      expect(text).not.toMatch(FORBIDDEN);
    }
    for (const link of within(area).getAllByRole("link"))
      expect(link.getAttribute("href")).toMatch(/^(#|\/solana|\/$)/);
    for (const form of container.querySelectorAll("form"))
      expect((form.getAttribute("method") ?? "get").toLowerCase()).toBe("get");
    expect(container.textContent).toMatch(
      /kein\s+Handel, keine Freigabe, keine Signatur/,
    );
    readOnly(fetch);
  });
});

// --- usePoll ---------------------------------------------------------------------------

function Probe({ path }: { path: string }) {
  const polled = usePoll<{ value: string }>(path, null, 0);
  return (
    <p data-testid="probe">
      {polled.state === "ready" ? polled.data.value : polled.state}
    </p>
  );
}

function deferredFetch() {
  const pending = new Map<string, (value: string) => void>();
  const fetch = vi.fn(
    (input: RequestInfo | URL) =>
      new Promise<Response>((resolve) => {
        pending.set(String(input), (value) =>
          resolve(new Response(JSON.stringify({ value }), { status: 200 })),
        );
      }),
  );
  return { fetch, pending };
}

describe("usePoll", () => {
  it("verwirft eine späte Antwort für einen verlassenen Pfad", async () => {
    const { fetch, pending } = deferredFetch();
    vi.stubGlobal("fetch", fetch);
    const view = render(<Probe path="overview?run=old" />);
    await waitFor(() =>
      expect(pending.has("/api/solana/overview?run=old")).toBe(true),
    );
    view.rerender(<Probe path="overview?run=new" />);
    await waitFor(() =>
      expect(pending.has("/api/solana/overview?run=new")).toBe(true),
    );
    await act(async () => pending.get("/api/solana/overview?run=new")!("NEU"));
    await waitFor(() =>
      expect(screen.getByTestId("probe").textContent).toBe("NEU"),
    );
    await act(async () => pending.get("/api/solana/overview?run=old")!("ALT"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByTestId("probe").textContent).toBe("NEU");
  });

  it("zeigt die alte Antwort auch dann nicht, wenn sie vor der neuen kommt", async () => {
    const { fetch, pending } = deferredFetch();
    vi.stubGlobal("fetch", fetch);
    const view = render(<Probe path="rug?run=old" />);
    await waitFor(() =>
      expect(pending.has("/api/solana/rug?run=old")).toBe(true),
    );
    view.rerender(<Probe path="rug?run=new" />);
    await waitFor(() =>
      expect(pending.has("/api/solana/rug?run=new")).toBe(true),
    );
    await act(async () => pending.get("/api/solana/rug?run=old")!("ALT"));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.getByTestId("probe").textContent).toBe("loading");
    await act(async () => pending.get("/api/solana/rug?run=new")!("NEU"));
    await waitFor(() =>
      expect(screen.getByTestId("probe").textContent).toBe("NEU"),
    );
  });
});

describe("Tiefenerhebung (Schema 4)", () => {
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("zeigt die Tiefenerhebung nur für einen Lauf, der eine hat", async () => {
    show(<TokenArea />, { lauf: RUN_B });
    const panel = await screen.findByRole("region", { name: "Tiefenerhebung" });
    await within(panel).findByRole("table", { name: "Verfolgte Launches" });
    expect(panel.textContent).toContain("2 von 3");
    expect(panel.textContent).toContain("Providerfehler");
    expect(panel.textContent).toMatch(/Reservierung, keine Rechnung/);
    cleanup();
    show(<TokenArea />, { lauf: RUN_A });
    const older = await screen.findByRole("region", { name: "Tiefenerhebung" });
    await within(older).findByText(/keine Tiefenerhebung/);
  });

  it("fragt für alle Läufe keine Tiefenerhebung ab", async () => {
    const { urls } = show(<TokenArea />, { lauf: "all" });
    const panel = await screen.findByRole("region", { name: "Tiefenerhebung" });
    expect(panel.textContent).toMatch(/genau einem Lauf/);
    expect(urls().some((url) => url.pathname === "/api/solana/depth")).toBe(
      false,
    );
  });

  it("markiert unvollständige Fenster und unbekannte Werte im Token-Detail", async () => {
    show(<TokenArea />);
    fireEvent.click(
      await screen.findByRole("button", { name: "Details zu <b>SYNA</b>" }),
    );
    const detail = screen.getByRole("region", { name: "Token-Detail" });
    const windows = await within(detail).findByRole("table", {
      name: "Handelsfenster des Launches",
    });
    expect(windows.textContent).toMatch(/Unvollständig: TRANSACTION_REFUSED/);
    const holders = within(detail).getByRole("table", {
      name: /Halterkonzentration/,
    });
    expect(holders.textContent).toContain("25 %");
    expect(holders.textContent).toContain("unbekannt");
    expect(detail.textContent).toMatch(/Keine Funding-Historie erhoben/);
  });

  it("benennt Läufe mit Tiefenerhebung in der Laufauswahl", () => {
    const entry = { ...CATALOG.runs[0], schema_version: 4 } as RunCatalogEntry;
    expect(runOptionLabel(entry)).toMatch(/Tiefenerhebung$/);
    expect(runOptionLabel(CATALOG.runs[0] as RunCatalogEntry)).not.toMatch(
      /Tiefenerhebung/,
    );
  });
});
