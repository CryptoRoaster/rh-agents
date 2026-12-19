// Labelled UI fixture: one synthetic paper pilot for the operational dashboard
// tests. Mints, times and lamport figures are invented; nothing is read from a
// pilot run. Its shape is the paper-trading API's view of a pilot.
import type {
  Book,
  PaperCatalog,
  PilotView,
  Position,
  RoleView,
} from "@/lib/paper-trading";

export const MINT_A = "SyntheticMintA111111111111111111111111111pump";
export const MINT_B = "SyntheticMintB222222222222222222222222222pump";
export const START = "2026-12-18T16:00:00+00:00";
export const END = "2026-12-18T16:30:00+00:00";

export function position(
  rule: Book["rule"],
  status: Position["status"],
  net: number | null,
  mint = MINT_A,
): Position {
  const closed = status === "CLOSED";
  return {
    rule,
    follow: 2,
    mint,
    status,
    entry: {
      decision_at: "2026-12-18T16:19:00+00:00",
      fill_at: "2026-12-18T16:19:00+00:00",
      mid_lamports_per_raw_token: "0.0000500",
      lamports_in: 100_000_000,
      tokens_minimum: 1_900_000_000_000,
    },
    agents_at_entry: null,
    sentinel_at_entry: null,
    security: { verified_at_entry: true, conditions: ["SECURITY_VERIFIED"] },
    exit: closed
      ? {
          reason: "TAKE_PROFIT",
          decision_at: "2026-12-18T16:20:00+00:00",
          fill_at: "2026-12-18T16:20:05+00:00",
          mid_lamports_per_raw_token: "0.0000650",
          return_mid: "0.3000",
          hold_seconds: 65,
          exit_real_sol_lamports: 20_000_000_000,
          sell_expected_lamports: 125_000_000,
          sell_minimum_lamports: 123_000_000,
        }
      : null,
    result:
      closed && net !== null
        ? {
            pnl_before_costs_lamports: net + 8_000_000,
            pnl_after_curve_fees_lamports: net + 4_000_000,
            pnl_after_all_costs_lamports: net,
          }
        : null,
    costs: null,
    unresolved: closed
      ? null
      : {
          reason:
            status === "OPEN"
              ? "EXIT_PENDING_RUN_ONGOING"
              : "UNEVIDENCED_NO_PROVEN_EXIT_STATE",
          last_quoted_state_at: null,
          note: "synthetic",
        },
  } as Position;
}

export function book(rule: Book["rule"], positions: Position[]): Book {
  const done = positions.filter((p) => p.status === "CLOSED");
  const open = positions.filter((p) => p.status === "OPEN").length;
  const unresolved = positions.filter((p) => p.status === "UNRESOLVED").length;
  const net = done.reduce(
    (s, p) => s + (p.result?.pnl_after_all_costs_lamports ?? 0),
    0,
  );
  const pending = open + unresolved > 0;
  return {
    rule,
    available: true,
    rule_text: `synthetic rule ${rule}`,
    capital_lamports: 1_000_000_000,
    portfolio_value_lamports: pending ? null : 1_000_000_000 + net,
    portfolio_basis: pending
      ? "NOT_PROVABLE_OPEN_POSITION_EXIT_PENDING"
      : "CAPITAL_PLUS_REALIZED_ALL_CLOSED",
    virtual_cash_end_lamports: null,
    realized_pnl_lamports: net,
    unrealized_pnl_lamports: pending ? null : 0,
    unrealized_basis: pending ? "NOT_PROVABLE" : "NO_OPEN_POSITION",
    pnl_before_costs_lamports: net,
    pnl_after_curve_fees_lamports: net,
    pnl_after_all_costs_lamports: net,
    costs_lamports: { curve_fees_and_impact: 0, haircut_network_and_rent: 0 },
    entries: positions.length,
    closed_trades: done.length,
    unresolved_positions: unresolved,
    open_positions: open,
    wins: done.filter((p) => (p.result?.pnl_after_all_costs_lamports ?? 0) > 0)
      .length,
    losses: done.filter(
      (p) => (p.result?.pnl_after_all_costs_lamports ?? 0) < 0,
    ).length,
    hit_rate: done.length ? "1.0000" : null,
    max_drawdown_lamports: done.length ? 0 : null,
    hold_seconds: null,
    mean_hold_seconds: null,
    best_trade_lamports: null,
    worst_trade_lamports: null,
    entry_refusals: {},
    decisions: 10,
    positions,
    positions_reason: null,
    equity: {
      basis: "REALIZED",
      points: [
        { at: START, lamports: 1_000_000_000, event: "START", follow: null },
        ...done.map((p) => ({
          at: p.exit?.fill_at ?? null,
          lamports: 1_000_000_000 + net,
          event: "EXIT" as const,
          follow: 2,
        })),
      ],
      unresolved_from: pending
        ? (positions.find((p) => p.status !== "CLOSED")?.entry.fill_at ?? null)
        : null,
      complete: !pending,
    },
    sample: { closed_trades: done.length, sufficient: false, note: "few" },
  };
}

const NAMES = [
  "COMMANDER",
  "ORBIT",
  "ATLAS",
  "SIGNAL",
  "VECTOR",
  "PULSE",
  "ANCHOR",
  "FUSE",
  "SENTINEL",
  "LEDGER",
];

export function roles(state: RoleView["state"] = "EVALUATED"): RoleView[] {
  return NAMES.map((name) => ({
    name,
    task: `Synthetische Aufgabe von ${name}`,
    kind:
      name === "COMMANDER" || name === "SENTINEL" ? "control" : "specialist",
    state,
    decisions: 12,
    usable: name === "PULSE" ? 2 : 12,
    verdicts: [[name === "PULSE" ? "NOT_TRIGGERED" : "OBSERVED", 10]],
    judgements: [],
    abstentions: [],
    evidence_gaps: [],
    latest: {
      at: "2026-12-18T16:21:00+00:00",
      judgement: `${name}_SYNTHETIC`,
      basis: null,
      evidence_available: ["curve_state"],
      evidence_missing: name === "FUSE" ? ["social"] : [],
    },
    last_instant_at: "2026-12-18T16:21:00+00:00",
    last_finding: null,
    blocked_entries: name === "PULSE" ? 9 : 0,
    blocking:
      name === "PULSE" ? [["PULSE_TRIGGERED_ON_EARLIER_VECTOR_SETUP", 9]] : [],
  }));
}

export function pilotView(overrides: Partial<PilotView> = {}): PilotView {
  return {
    id: "stream-paper-pilot-03",
    number: 3,
    approval_id: "SYNTHETIC_PILOT_03",
    run_id: "00000000-0000-4000-8000-000000000003",
    code_sha: "f".repeat(40),
    plan_digest: "d",
    study: {
      name: "stream-paper-synthetic.json",
      version: "stream-paper-evaluation-v2",
      written_at: END,
      claim: "synthetic",
      trade_release: "NOT_GRANTED",
    },
    replay: { equivalent: true },
    recompute: { status: "MATCH" },
    files: {},
    last_data_at: END,
    terms: {
      virtual_capital_lamports: 1_000_000_000,
      entry_lamports: 100_000_000,
      take_profit: "0.25",
      stop_loss: "-0.20",
      max_hold_seconds: 300,
      haircut_bps: 100,
      network_fee_lamports_per_side: 105_000,
      token_account_rent_lamports: 2_039_280,
      rules: "paper-stream-pilot-v2",
    },
    books: [
      book("AGENTS", [position("AGENTS", "CLOSED", 22_000_000)]),
      book("FLOW_MOMENTUM", [position("FLOW_MOMENTUM", "CLOSED", 16_000_000)]),
      book("FIRST_SECURE_INSTANT", [
        position("FIRST_SECURE_INSTANT", "UNRESOLVED", null, MINT_B),
      ]),
    ],
    activity: {
      discovery: { new_curves: 400 },
      selection: {
        pool: 404,
        by_origin: { RUN: 400, HISTORY: 4 },
        screens: 5,
        holder_reads: 4,
        states: { FOLLOWED: 3 },
      },
      candidates: {
        pool: 404,
        screened_curves: 200,
        passed_screen: 9,
        follows: 3,
        eligible_instants: 12,
        holder_reads: 4,
        screens: 5,
        last_refusal_per_curve: { LIQUIDITY_BELOW_MIN: 90, MAYHEM_CURVE: 80 },
        left_pool: {},
        final_states: null,
      },
      chosen: [
        {
          mint: MINT_A,
          origin: "RUN",
          state: "FOLLOWED",
          detected_at: START,
          screened_at: START,
          screen: "screen:2",
          real_sol_lamports: 15_000_000_000,
          inflow_lamports: 1_000_000_000,
          inflow_sol_per_minute: "1.5",
          top10_share_excl_curve: "0.20",
        },
      ],
      follows: [
        {
          number: 2,
          mint: MINT_A,
          trades: 120,
          coverage: "CONTINUOUS",
          join: "POST_LAUNCH",
          mayhem: false,
          release_reason: "STREAM_END",
        },
      ],
      eligible_instants: 12,
      decisions: 12,
      security: {
        instants: { evaluated: 12, verified: 12 },
        required_evidence_missing: {},
        optional_analysis_missing: {},
      },
      agents: {
        usable: {},
        verdicts: null,
        commander: { OBSERVE_MODE: 12 },
        sentinel: null,
        pulse_triggers: 2,
        vector_setups: 5,
        executions_forwarded: 0,
      },
      resources: {
        reserved_credits: { used: 280, limit: 321 },
        http_reads: { used: 9, limit: 12 },
        messages: { used: 2000, limit: 10000 },
        bytes: { used: 1_000_000, limit: 10_000_000 },
        subscriptions: { used: 5, limit: 8 },
        estimated_credits: 40,
        estimate_label: "ESTIMATE",
        trades_received: 150,
        run_seconds: 1800,
      },
    },
    no_trade_causes: [],
    warnings: [],
    status: {
      phase: "COMPLETED",
      approval_id: "SYNTHETIC_PILOT_03",
      approval: "RETIRED",
      approval_state_after: "CONSUMED",
      exit_code: "0",
      started_at: START,
      ended_at: END,
      duration_seconds: 1800,
      planned_end_at: END,
      stream_end: "RUN_TIME_REACHED",
      stop_reason: null,
      halted: false,
      watchdog: null,
      progress: null,
    },
    label: "HYPOTHETICAL_NOT_EXECUTABLE",
    claim: "synthetic",
    trade_release: "NOT_GRANTED",
    read_at: "2026-12-18T18:00:00+00:00",
    live: null,
    agents: {
      state: "EVALUATED",
      instants: 12,
      ledger_entries: 0,
      pulse_triggers: 2,
      vector_setups: 5,
      note: "synthetic",
      roles: roles(),
    },
    network: {
      edges: [{ from: "ORBIT", to: "ATLAS", instants: 12 }],
      note: "synthetic",
      active: false,
    },
    timeline: {
      events: [
        {
          at: END,
          kind: "RUN_ENDED",
          actor: "RUNNER",
          code: "RUN_TIME_REACHED",
          tone: "info",
        },
        {
          at: "2026-12-18T16:20:05+00:00",
          kind: "PAPER_SELL",
          actor: "PAPER",
          code: "TAKE_PROFIT",
          tone: "success",
          rule: "AGENTS",
          mint: MINT_A,
          net_lamports: 22_000_000,
        },
        {
          at: "2026-12-18T16:19:00+00:00",
          kind: "PAPER_BUY",
          actor: "PAPER",
          code: "ENTRY",
          tone: "info",
          rule: "AGENTS",
          mint: MINT_A,
          lamports: 100_000_000,
        },
        {
          at: "2026-12-18T16:18:00+00:00",
          kind: "AGENT_VERDICT",
          actor: "COMMANDER",
          code: "NO_ENTRY",
          tone: "warning",
          follow: 2,
          failed: ["FUSE_NOT_ADVERSE"],
        },
        {
          at: "2026-12-18T16:05:00+00:00",
          kind: "SECURITY_REJECTED",
          actor: "ATLAS",
          code: "REJECTED:HOLDER_CONCENTRATION_ABOVE_LIMIT",
          tone: "danger",
          mint: MINT_B,
          top10_share: "0.61",
        },
        {
          at: "2026-12-18T16:01:00+00:00",
          kind: "TOKEN_DISCOVERED",
          actor: "ORBIT",
          code: "DETECTED",
          tone: "info",
          mint: MINT_A,
        },
      ],
      total: 6,
      truncated: false,
      discoveries_shown: 1,
      counts: { TOKEN_DISCOVERED: 1 },
      sources: {},
      first_at: START,
      last_at: END,
    },
    ...overrides,
  } as PilotView;
}

export function catalogOf(
  views: PilotView[],
  running: string[] = [],
): PaperCatalog {
  return {
    view: "paper-trading-view-v1",
    root_found: true,
    pilots: views.map((v) => ({
      id: v.id,
      number: v.number,
      approval_id: v.approval_id,
      phase: v.status.phase,
      approval: v.status.approval,
      started_at: v.status.started_at,
      ended_at: v.status.ended_at,
      stream_end: v.status.stream_end,
      evaluated: v.study !== null,
      books: [],
      warnings: v.warnings,
      last_data_at: v.last_data_at,
    })),
    default_pilot: running[0] ?? views[0]?.id ?? null,
    latest_completed:
      views.find((v) => v.status.phase === "COMPLETED")?.id ?? null,
    running,
    open_approvals: [],
    label: "HYPOTHETICAL_NOT_EXECUTABLE",
    claim: "synthetic",
    trade_release: "NOT_GRANTED",
    read_at: "2026-12-18T18:00:00+00:00",
    scope: "one book per pilot",
  } as PaperCatalog;
}
