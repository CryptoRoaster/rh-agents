import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { WalletArea } from "@/components/solana/ck/areas/wallets";
import { solanaTarget, tradersPath, walletTradesPath } from "@/lib/solana";

// The area only reads; the shell's navigation hooks are never called here, but
// the shell module imports them.
vi.mock("next/navigation", () => ({
  usePathname: () => "/solana/wallets",
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

// Labelled UI fixture: synthetic addresses and values for component tests only.
const WALLET = "Synthetic1111111111111111111111111111111111";
const FUNDER = "SyntheticFunder11111111111111111111111111111";
const SERVICE = "SyntheticService1111111111111111111111111111";
const MINT = "SyntheticMint1111111111111111111111111111111";
const SIGNATURE = "SyntheticSignature1111111111111111111111111111111111111111";

function summary(overrides: Record<string, unknown> = {}) {
  return {
    available: true,
    rules_version: "wi-v1",
    wallets: { total: 2, by_kind: { SIGNING_KEY: 1, PDA: 1 } },
    roles: { CURVE_CREATOR: 1 },
    creators: {
      verified_onchain: 7,
      creator_field_is_pda: 1,
      claimed_by_provider: 5,
      provider_claim_only: 3,
      repeat_verified: 2,
      repeat_claimed: 0,
      launches_claim_differs_from_onchain: 1,
    },
    launches: {
      total: 1,
      by_mode: { MAYHEM: 1 },
      by_creator_status: { VERIFIED_ONCHAIN_ACCOUNT: 1 },
      authority_read: 1,
      holder_aggregates: 0,
    },
    evidence: { by_type: { ONCHAIN_ACCOUNT_READ: 2 }, by_quality: { HIGH: 2 } },
    incidents: { by_status: {}, by_type: {} },
    external_labels: {
      by_label: { '<img src=x onerror="alert(1)">': 1 },
      verification: "EXTERNAL_UNVERIFIED",
      note: "claims",
    },
    risk_levels: { UNKNOWN: 2, CONFIRMED_RUG: 0 },
    risk_note: "UNKNOWN is not risk-free: it means not assessed.",
    service_wallets: 0,
    funding_edges: { real: 11, fixture: 4 },
    missing_evidence: ["NO_FUNDING_EVIDENCE: transfers were never read"],
    sources: [],
    ...overrides,
  };
}

const ROW = {
  address: WALLET,
  address_kind: "SIGNING_KEY",
  roles: ["CURVE_CREATOR"],
  creator_launches: 1,
  claimed_launches: 0,
  verification: "VERIFIED_ONCHAIN",
  first_seen_at: null,
  last_seen_at: null,
  last_verified_slot: 7,
  last_analyzed_at: null,
  risk_level: "UNKNOWN",
  is_fixture: false,
};

function detail(address: string, edges: unknown[] = []) {
  return {
    address,
    as_of: null,
    address_kind: "SIGNING_KEY",
    verification: "VERIFIED_ONCHAIN",
    first_seen_at: null,
    last_seen_at: null,
    last_verified_slot: 7,
    last_analyzed_at: null,
    analysis_note: '<script>alert("x")</script> provider note',
    roles: [
      {
        role: "CURVE_CREATOR",
        launch_mint: MINT,
        verification: "VERIFIED_ONCHAIN",
        known_at: null,
      },
    ],
    roles_truncated: false,
    launches: [
      {
        mint: MINT,
        curve_account: null,
        launch_signature: null,
        launched_at: null,
        launch_mode: "MAYHEM",
        price_quality: "VIRTUAL_ADJUSTED",
        liquidity_quality: "REAL_RESERVES",
        creator_status: "VERIFIED_ONCHAIN_ACCOUNT",
        relation: "ONCHAIN_CREATOR",
        creator_claimed: null,
        creator_onchain: address,
        authority_status: "READ",
        mint_authority: null,
        freeze_authority: null,
        outcomes: [
          {
            window_seconds: 300,
            stored_status: "MEASURED",
            comparable: false,
            price_change: "-0.9",
          },
        ],
        is_fixture: false,
      },
    ],
    launches_truncated: false,
    launch_modes: { MAYHEM: 1 },
    evidence: [],
    evidence_truncated: false,
    reputation: {
      current: "UNKNOWN",
      note: "UNKNOWN is not risk-free.",
      history: [],
    },
    incidents: [],
    service_labels: [],
    external_labels: [],
    connections: {
      edges,
      truncated: false,
      funding_evidence: edges.length ? "PRESENT" : "NONE",
      note: edges.length
        ? null
        : "No funding evidence in the memory: transfers were never read.",
    },
  };
}

function edge(overrides: Record<string, unknown> = {}) {
  return {
    id: "e1",
    source: FUNDER,
    target: WALLET,
    relation: "SOL_TRANSFER",
    asset: "SOL",
    amount_raw: "1000",
    signature: null,
    slot: 1,
    occurred_at: null,
    finality: "CONFIRMED",
    evidence_quality: "HIGH",
    is_fixture: true,
    ...overrides,
  };
}

function graph(edges: unknown[] = [], overrides: Record<string, unknown> = {}) {
  const others = new Set<string>();
  for (const item of edges as { source: string; target: string }[]) {
    if (item.source !== WALLET) others.add(item.source);
    if (item.target !== WALLET) others.add(item.target);
  }
  return {
    root: WALLET,
    depth: 1,
    nodes: [
      { address: WALLET, depth: 0, service: false, expanded: true },
      ...[...others].map((address) => ({
        address,
        depth: 1,
        service: address === SERVICE,
        expanded: false,
      })),
    ],
    edges,
    truncated: false,
    truncation_reasons: [],
    note: "Only evidenced relations held in the memory; empty is not 'none on chain'.",
    ...overrides,
  };
}

const ANALYSIS = {
  eligible_creators: 3,
  analysed: 1,
  analysed_eligible: 1,
  not_analysed: 2,
  partially_analysed: 0,
  coverage: { HISTORY_TRUNCATED: 1 },
  queue: { QUEUED: 2 },
  transactions_cached: 1,
  transactions_fetched: 1,
  cache_hits: 0,
  provider_spend: {
    fixture: { requests: 4, expected_credits: 4, reserved_credits: 31 },
  },
  billed_credits: "UNKNOWN",
  billed_note: "Reserved credits are a cap, not a bill.",
  funding_edges: { real: 0, fixture: 1 },
  known_funders: 0,
  outgoing_transfers: 0,
  shared_funding_sources: {
    count: 0,
    services_excluded: 0,
    truncated: false,
    note: "A shared funder is a relation, not proof of common control.",
  },
  open_work: { queued: 2, pending_transactions: 0, partial_histories: 0 },
  repeat_creators: 0,
  service_wallets: 0,
  runs: [
    {
      run_id: "r1",
      profile: "TEST",
      status: "FINISHED",
      stop_reason: null,
      started_at: "2026-12-08T10:00:00+00:00",
      finished_at: null,
      is_fixture: true,
    },
  ],
  cost_model: [
    {
      wallets_requested: 25,
      profile: "LEAN_PILOT",
      primaries: 25,
      funders_expected: 7.5,
      requests_expected: 335,
      expected_credits: {
        if_signatures_bill_1: 335,
        if_signatures_bill_10: 628,
        basis: "conflict",
      },
      reserved_credits_expected: 3215,
      hard_maximum: { reserved_credits: 4275, requests: 450, wallets: 50 },
      fits_wallet_intel_day_share: true,
      discovery_room_left_today: 13000,
    },
  ],
  budget_ledger: { connected: false, reason: "no budget credentials" },
  note: "missing evidence",
};

const QUEUE = {
  total: 2,
  limit: 25,
  offset: 0,
  items: [
    {
      batch_id: "b1",
      address: WALLET,
      priority: 25,
      reasons: ["NOT_ANALYSED", "VERIFIED_CREATOR"],
      comparison_sample: false,
      state: "QUEUED",
      note: null,
      enqueued_at: null,
    },
  ],
};

function funding(address: string, edges: unknown[] = []) {
  return {
    address,
    as_of: null,
    checkpoint: {
      profile: "LEAN_PILOT",
      hop: 0,
      analysed_at: "2026-12-08T10:00:00+00:00",
      coverage: "HISTORY_TRUNCATED",
      reached_start: false,
      signatures_seen: 1000,
      pending_transactions: 0,
      transactions_fetched: 10,
      cache_hits: 0,
      gaps: 0,
      requests: 11,
      credits_reserved: 110,
      credits_expected: 11,
      is_fixture: true,
    },
    first_listed_funding: {
      status: "UNKNOWN",
      funder: null,
      signature: null,
      kind: null,
    },
    original_funding: {
      status: "NOT_VERIFIED",
      reason: "PROVIDER_ARCHIVE_COMPLETENESS_NOT_VERIFIED",
    },
    earliest_observed_inflow: null,
    zero_balance_deposits: 1,
    incoming: edges,
    outgoing: [],
    timeline: edges,
    truncated: false,
    withdrawn_edges: 0,
    proofs: [],
    unknown_reasons: [
      "HISTORY_TRUNCATED: older history exists that was not read",
      "FIRST_FUNDING_UNKNOWN: only a complete history can name it",
    ],
    note: "A connection to a flagged wallet is a relation, not proof of fraud.",
  };
}

function fundingEdge(overrides: Record<string, unknown> = {}) {
  return {
    direction: "incoming",
    source: FUNDER,
    target: WALLET,
    counterparty: FUNDER,
    relation: "FUNDING_PROVEN",
    asset: "SOL",
    amount_raw: "1000",
    signature: null,
    slot: 3,
    occurred_at: null,
    finality: "FINALIZED",
    evidence_quality: "HIGH",
    counterparty_service: false,
    counterparty_risk: "LINKED_RISK",
    is_fixture: true,
    ...overrides,
  };
}

type Routes = [string, unknown][];

// Labelled UI fixture: observed curve trades (wallet schema v4).
const TRADE_SUMMARY = {
  available: true,
  scope: "Recorded pump.fun curve trades",
  label: "OBSERVED_ONLY",
  trades: 3887,
  truncated: false,
  buys: 2044,
  sells: 1843,
  first_trade_at: "2026-12-21T05:11:34+00:00",
  last_trade_at: "2026-12-21T19:41:28+00:00",
  wallets: 1835,
  mints: 85,
  wallets_in_memory: 0,
  wallets_evaluable: 328,
  wallets_sufficient: 2,
  wallets_history_complete: 964,
  wallets_with_sells_without_buy: 871,
  wallets_with_open_positions: 931,
  wallets_bot_like: 12,
  sufficient_rule: "at least 10 closed positions",
  import: {
    journals: [
      {
        label: "stream-paper-pilot-13",
        source_key: "journal:x",
        status: "COMPLETE",
        lines_done: 9000,
        counts: { trade_events: 300 },
        updated_at: null,
      },
    ],
    complete: 1,
    failed_tx_excluded: 21515,
    duplicates_skipped: 0,
    rejects: {},
    provider_calls: 0,
  },
  most_active: [
    {
      address: WALLET,
      trades: 75,
      mints: 17,
      positions_closed: 25,
      history: "INCOMPLETE",
      verdict: "INSUFFICIENT_DATA",
      bot_like: true,
      in_memory: true,
    },
  ],
  most_active_rule: "by observed trade count, never by result",
  addresses: { registered: 472, traders: 1835, overlap: 11, unique: 2296 },
};

const TRADER = {
  address: WALLET,
  trades: 75,
  buys: 40,
  sells: 35,
  mints: 17,
  positions_closed: 25,
  positions_open: 3,
  realized_observed_lamports: null,
  known_fees_lamports: 9000,
  trades_with_known_network_cost: 2,
  trades_without_known_network_cost: 50,
  wins: 10,
  closed_sample: 25,
  hit_rate: "0.4",
  hold_seconds_median: 2,
  sells_without_buy: 4,
  matched_sell_share: "0.75",
  history: "INCOMPLETE",
  verdict: "INSUFFICIENT_DATA",
  evaluable: true,
  bot_like: true,
  gaps: [],
  first_trade_at: "2026-12-21T05:11:34+00:00",
  last_trade_at: "2026-12-21T19:41:28+00:00",
  last_fetch_at: null,
  registered: true,
  roles: ["TRADER"],
  enrichment: "QUEUED",
};

const TRADERS = {
  available: true,
  total: 1835,
  offset: 0,
  limit: 25,
  rule: "every observed trader address",
  rows: [TRADER],
};

const MEASUREMENT = {
  available: true,
  kind: "LIVE",
  by_pass_rules: {
    "wi-enrich-pass-v1": {
      passes: 2,
      requests: 117,
      reserved: 990,
      not_ok: 13,
      trades_added: 45,
      items_done: 28,
      items_fully_covered: 0,
      cache_hits: 0,
      discoveries_found: 0,
      wallets_touched: 20,
      billed_estimate: 117,
      reserved_per_added_trade: 22,
      requests_per_added_trade: 2.6,
      reserved_per_closed_gap: null,
      requests_per_wallet: 5.8,
      not_ok_share: 0.1111,
    },
  },
  comparison: {
    wallets_compared: 20,
    wallets_with_improved_cost_basis: 2,
    sells_without_buy_resolved: 11,
    sufficient_before: 2,
    sufficient_after: 3,
    evaluable_before: 328,
    evaluable_after: 329,
    basis: "identical stored trades",
  },
  unreadable: {
    TRANSACTION_VERSION_1_NOT_YET_READ: 12,
    PUMP_AMM_TRADE_NOT_DECODED: 5,
  },
  accounts: { available: false },
};

const WALLET_TRADES = {
  available: true,
  address: WALLET,
  in_memory: true,
  truncated: false,
  trades_total: 2,
  performance: {
    verdict: "INSUFFICIENT_DATA",
    verdict_rule: "at least 10 closed positions",
    history: "INCOMPLETE",
    gaps: ["SELLS_WITHOUT_OBSERVED_BUY", "NETWORK_FEES_NOT_OBSERVED"],
    fees_not_observed: ["NETWORK_FEE", "PRIORITY_FEE", "TIP"],
    bot_like: false,
    trades: 2,
    buys: 0,
    sells: 2,
    mints: 1,
    realized_observed_lamports: null,
    cost_basis_matched_lamports: 0,
    known_fees_lamports: 15000000,
    positions_closed: 0,
    positions_open: 0,
    open_cost_basis_lamports: 0,
    wins: 0,
    losses: 0,
    hit_rate: null,
    hold_seconds_median: null,
    hold_seconds_max: null,
    sells_without_buy: 2,
    unmatched_tokens: 100,
    proceeds_unknown_basis_lamports: 1500000000,
    matched_sell_share: "0.0000",
    non_sol_trades: 0,
  },
  trades: [
    {
      signature: SIGNATURE,
      event_index: 0,
      slot: 7,
      event_time: "2026-12-21T12:00:00+00:00",
      mint: MINT,
      side: "SELL",
      quote: "SOL",
      quote_amount: "1500000000",
      token_amount: "100",
      known_fees: "15000000",
      curve_kind: "STANDARD",
      source: "stream-paper-pilot-13",
    },
  ],
};

const ENRICHMENT = {
  available: true,
  scope: "Trade histories of the selected wallets",
  controller: {
    series_id: "RH_WALLET_ENRICHMENT_SERIES_01",
    state: "WAITING_FOR_BUDGET",
    reported_state: "WAITING_FOR_BUDGET",
    reason: "BUDGET:SERIES_DAY",
    window_id: null,
    current_wallet: WALLET,
    current_mint: MINT,
    started_at: "2026-12-23T10:00:00+00:00",
    progress_at: "2026-12-23T10:20:00+00:00",
    heartbeat_at: "2026-12-23T10:30:00+00:00",
    resume_at: "2026-12-24T00:00:00+00:00",
    is_fixture: true,
  },
  batch: {
    batch_id: "00000000-0000-0000-0000-000000000001",
    wallets: [
      {
        address: WALLET,
        priority: 6,
        reasons: ["CLOSED_POSITIONS_5_PLUS", "MISSING_COST_BASIS"],
        comparison_sample: false,
        state: "QUEUED",
        items: { DONE: 2, PENDING: 3 },
      },
    ],
    items: { DONE: 2, PENDING: 3 },
    items_total: 5,
  },
  wallets_selected: 20,
  wallets_done: 7,
  wallets_remaining: 13,
  quality: {
    transactions: { TRADE: 11, TRANSFER_IN: 2, UNSUPPORTED: 1 },
    trades_added: 11,
    transactions_known_skipped: 40,
    token_accounts_confirmed: 9,
    token_accounts_not_confirmed: 1,
    items_failed: 1,
    items_skipped: 0,
    unsupported: 1,
    items_fully_covered: 8,
    items_done: 28,
    items_total: 130,
  },
  credits: {
    requests: 62,
    reserved: 571,
    expected: 62,
    requests_today: 30,
    reserved_today: 280,
    not_ok: 1,
    basis: "the wallet memory's audit of every request",
  },
  last_pass: null,
  last_progress_at: "2026-12-23T10:20:00+00:00",
};

// Labelled UI fixture: the permanent operation (wallet schema 8), synthetic.
const PERMANENT = {
  lifecycle: {
    NEW: 1200,
    QUEUED: 40,
    IN_ANALYSIS: 5,
    SUFFICIENT: 13,
    PARTIAL: 7,
  },
  populations: {
    register: 4123,
    traders: 2473,
    wallets: 2452,
    not_wallets: 21,
    by_kind: { SIGNING_KEY: 2452, PROGRAM_DERIVED: 21 },
    roles: { TRADER: 2473, CURVE_CREATOR: 221 },
  },
  new_traders_24h: 638,
  origin: {
    total: { MARKET_OBSERVATION: 638, HISTORICAL_IMPORT: 1835 },
    by_day: [{ day: "2026-12-26", MARKET_OBSERVATION: 638 }],
  },
  queue: {
    items: { PENDING: 216, LISTED: 10, DONE: 88 },
    open_items: 226,
    open_wallets: 45,
    in_analysis: [WALLET],
  },
  analysis: {
    last_success_at: new Date(Date.now() - 60_000).toISOString(),
    windows_today: 2,
    trades_added_today: 571,
  },
  budget: {
    enrichment_reserved_today: 6660,
    enrichment_requests_today: 666,
    billed_today: null,
  },
  efficiency: {
    days: 7,
    reserved_per_new_wallet: 1.9,
    reserved_per_added_trade: 11.7,
    reserved_per_newly_sufficient_wallet: null,
    avoided_requests: 104,
    cache_hit_rate: 0.15,
    enrichment_reserved: 6660,
    enrichment_requests: 666,
    discovery_reserved: 1230,
    basis: "reserved",
  },
  quality: {
    sufficient: 13,
    partial: 7,
    missing_cost_basis: 900,
    items_failed_or_skipped: 0,
    transactions: { TRADE: 1333, UNSUPPORTED: 47, NO_TOKEN_CHANGE: 23 },
    unsupported_7d: 17,
    became_sufficient_by_day: [],
    selection_bias: "watched markets only",
  },
  pumpswap_program: "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
};

// Labelled UI fixture: a continuous operation with real-looking but synthetic
// counts; two recorded days only (a day without records is not drawn).
const OPERATION = {
  available: true,
  schema: 7,
  controller: {
    series_id: "RH_WALLET_ENRICHMENT_SERIES_03",
    state: "WAITING_FOR_WORK",
    stored_state: "WAITING_FOR_WORK",
    reason: "NO_CANDIDATES",
    reporting: true,
    heartbeat_at: new Date(Date.now() - 20_000).toISOString(),
    current_wallet: null,
    resume_at: "2026-12-27T10:10:00+00:00",
  },
  discovery: {
    state: "WATCHING",
    reason: null,
    launch_feed: "CONNECTED",
    watching: [MINT],
    last_trade_at: "2026-12-27T10:00:00+00:00",
    last_new_trader_at: "2026-12-27T10:00:00+00:00",
    last_launch_at: null,
    session_bytes: 1200,
    sessions: 3,
    reconnects: 1,
    trades_new: 40,
    traders_new: 12,
    errors: {},
    reporting: true,
  },
  next_step: {
    code: "RESUME_WAITING_FOR_WORK",
    at: "2026-12-27T10:10:00+00:00",
    reason: "NO_CANDIDATES",
  },
  growth: {
    unique_addresses: 2310,
    registered: 2310,
    traders: 1849,
    new_traders_today: 14,
    new_traders_7d: 1849,
    new_traders_30d: 1849,
    imported_today: 14,
    recurring_traders: 3,
    bot_like: 4,
    trades_today: 52,
    trades_live: 40,
    creators: 221,
    in_queue: 48,
    pending_intake: 1757,
    analysed: 12,
    auto_admitted: 5,
    improved_history: 19,
    last_trade_received_at: "2026-12-27T10:00:00+00:00",
    last_trade_imported_at: "2026-12-27T10:00:02+00:00",
    last_live_trade_at: "2026-12-27T10:00:00+00:00",
  },
  history: [
    {
      day: "2026-12-25",
      new_traders: 0,
      cumulative_traders: 1835,
      new_trades: 45,
      history_trades_added: 45,
      live_new_traders: 0,
      discovery_credits_reserved: 0,
      discovery_credits_estimated: "0",
      reserved_per_new_trader: null,
    },
    {
      day: "2026-12-27",
      new_traders: 14,
      cumulative_traders: 1849,
      new_trades: 52,
      history_trades_added: 12,
      live_new_traders: 12,
      discovery_credits_reserved: 123,
      discovery_credits_estimated: "9",
      reserved_per_new_trader: 10.3,
    },
  ],
  discovery_budget: {
    day: "2026-12-27",
    reserved_today: 123,
    estimated_today: "9",
    billed_today: null,
    connected_seconds_today: 600,
    outage_seconds_today: 5,
    reconnects_today: 1,
    trades_today: 40,
    traders_new_today: 12,
    launches_today: 30,
    tasks_created_today: 9,
    errors_today: {},
  },
  markets: { CANDIDATE: 20, RESTING: 4, WATCHING: 1 },
};

function routes(
  options: {
    graph?: unknown;
    funding?: unknown;
    analysis?: unknown;
    summary?: unknown;
    trades?: unknown;
    walletTrades?: unknown;
    enrichment?: unknown;
    traders?: unknown;
    measurement?: unknown;
    operation?: unknown;
  } = {},
): Routes {
  return [
    ["solana/wallets/operation", options.operation ?? OPERATION],
    [
      "solana/wallets/enrichment/measurement",
      options.measurement ?? MEASUREMENT,
    ],
    ["solana/wallets/enrichment", options.enrichment ?? ENRICHMENT],
    ["solana/wallets/trades/wallets", options.traders ?? TRADERS],
    ["solana/wallets/trades/summary", options.trades ?? TRADE_SUMMARY],
    [`solana/wallets/${WALLET}/trades`, options.walletTrades ?? WALLET_TRADES],
    [
      "solana/wallets/intelligence",
      { available: false, reason: "WALLET_SCHEMA_BELOW_10 (fixture)" },
    ],
    ["solana/wallets/summary", options.summary ?? summary()],
    [
      "solana/wallets/system",
      { available: false, reason: "MONITOR_NOT_RUNNING: fixture" },
    ],
    [
      "solana/strategy-research/quality",
      { available: false, reason: "WALLET_SCHEMA_BELOW_12: fixture" },
    ],
    ["solana/wallets/analysis/queue", QUEUE],
    ["solana/wallets/analysis", options.analysis ?? ANALYSIS],
    [`solana/wallets/${WALLET}/funding`, options.funding ?? funding(WALLET)],
    [`solana/wallets/${WALLET}/graph`, options.graph ?? graph()],
    [`solana/wallets/${FUNDER}/funding`, funding(FUNDER)],
    [
      `solana/wallets/${FUNDER}/graph`,
      { ...graph(), root: FUNDER, nodes: [{ address: FUNDER, depth: 0 }] },
    ],
    [`solana/wallets/${FUNDER}`, detail(FUNDER)],
    [`solana/wallets/${WALLET}`, detail(WALLET)],
    ["solana/wallets?", { items: [ROW], limit: 25, offset: 0, has_more: true }],
  ];
}

function respond(table: Routes, failing: string[] = []) {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (failing.some((part) => url.includes(part)))
      return new Response("{}", { status: 503 });
    const hit = table.find(([prefix]) => url.includes(prefix));
    if (hit === undefined) return new Response("{}", { status: 404 });
    return new Response(JSON.stringify(hit[1]), { status: 200 });
  });
}

function setup(table: Routes = routes(), failing: string[] = []) {
  const fetch = respond(table, failing);
  vi.stubGlobal("fetch", fetch);
  const view = render(<WalletArea />);
  const urls = () => fetch.mock.calls.map((call) => String(call[0]));
  return { fetch, urls, ...view };
}

// The four reads the wallet area starts with: summary, analysis, list, queue.
function initialReads(sent: string[]): boolean {
  const paths = sent.map((url) => url.split("?")[0]);
  return [
    "/api/solana/wallets/summary",
    "/api/solana/wallets/analysis",
    "/api/solana/wallets",
    "/api/solana/wallets/analysis/queue",
  ].every((path) => paths.includes(path));
}

async function openWallet() {
  const table = await screen.findByRole("table", { name: "Wallets" });
  fireEvent.click(
    within(table).getByRole("button", { name: /im Detail öffnen/ }),
  );
  return screen.findByRole("region", { name: "Wallet-Detail" });
}

function detailStatus(): string {
  const view = screen.getByRole("region", { name: "Wallet-Detail" });
  return (
    within(view)
      .getAllByRole("status")
      .map((item) => item.textContent ?? "")
      .find((item) => item.startsWith("Im Detail")) ?? ""
  );
}

function readOnly(fetch: ReturnType<typeof respond>) {
  for (const [input, init] of fetch.mock.calls) {
    expect(init?.method ?? "GET").toBe("GET");
    // The wallet routes, and the one read of the research's data quality.
    expect(String(input)).toMatch(
      /^\/api\/solana\/(wallets|strategy-research\/quality\?period=7d$)/,
    );
  }
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Wallet Intelligence (Cockpit)", () => {
  it("zeigt die Funding-Abdeckung jeder Wallet schon in der Liste", async () => {
    const rows = [
      {
        ...ROW,
        history_coverage: "HISTORY_COMPLETE",
        history_coverage_fixture: false,
        last_analyzed_at: "2026-12-08T10:00:00+00:00",
      },
      {
        ...ROW,
        address: FUNDER,
        history_coverage: "HISTORY_PARTIAL",
        history_coverage_fixture: true,
      },
      {
        ...ROW,
        address: SERVICE,
        history_coverage: null,
        history_coverage_fixture: null,
      },
    ];
    const table = routes().map(([prefix, body]): [string, unknown] =>
      prefix === "solana/wallets?"
        ? [prefix, { items: rows, limit: 25, offset: 0, has_more: false }]
        : [prefix, body],
    );
    const { fetch } = setup(table);
    const list = await screen.findByRole("table", { name: "Wallets" });
    const cells = within(list)
      .getAllByRole("row")
      .slice(1)
      .map((row) => row.querySelectorAll("td")[4].textContent ?? "");
    expect(cells[0]).toMatch(/^Belegt: Historie vollständig gelesen/);
    expect(cells[1]).toMatch(/^Teilweise abgedeckt: Historie unterbrochen/);
    expect(cells[1]).toMatch(/Testdaten|Fixture/);
    expect(cells[2]).toBe("Unbekannt: noch nicht analysiert");
    expect(
      within(list).getByRole("columnheader", { name: "Funding-Abdeckung" }),
    ).toBeTruthy();
    readOnly(fetch);
  });

  it("sagt, wenn die Wallet-Datenbank nicht eingerichtet ist, und liest nichts weiter", async () => {
    const { fetch, urls } = setup([
      [
        "solana/wallets/summary",
        { available: false, reason: "NOT_CONFIGURED: no wallet database" },
      ],
    ]);
    const empty = await screen.findByText(
      /Wallet-Datenbank nicht eingerichtet/,
    );
    expect(empty.parentElement?.textContent).toMatch(/NOT_CONFIGURED/);
    expect(empty.parentElement?.textContent).toMatch(/keine Entwarnung/);
    expect(screen.getByRole("note").textContent).toMatch(
      /Die Wallet-Datenbank ist laufübergreifend: Trade-Historien aus den Stream-Aufzeichnungen und der Anreicherung, das Ersteller-Register aus den importierten Launches \(LIVE01, LIVE02\)/,
    );
    expect(urls()).toEqual(["/api/solana/wallets/summary"]);
    readOnly(fetch);
  });

  it("zeigt Kennzahlen mit Evidenzklassen, Unbekannt als nicht risikofrei und die Legende", async () => {
    const { fetch, container } = setup();
    const figures = await screen.findByRole("region", {
      name: "Ersteller-Register",
    });
    const text = figures.textContent ?? "";
    expect(text).toMatch(/7Ersteller, on-chain verifiziert/);
    expect(text).toMatch(/3Ersteller nur laut Provider/);
    expect(text).toMatch(
      /nicht on-chain bestätigt; Provider-Angaben gesamt: 5/,
    );
    expect(text).toMatch(/11Belegte Funding-Kanten/);
    expect(text).toMatch(
      /zusätzlich 4 synthetische Fixture-Kanten, nicht gezählt/,
    );
    expect(text).toMatch(/Unbekannt ist nicht risikofrei/);
    expect(
      within(figures).getByRole("list", { name: "Fehlende Belege" })
        .textContent,
    ).toMatch(/NO_FUNDING_EVIDENCE/);
    await vi.waitFor(() =>
      expect(figures.textContent).toMatch(
        /1 \/ 3Ersteller vollständig analysiert.*Teilweise abgedeckt: 0 · Unbekannt \(nicht analysiert\): 2/,
      ),
    );
    const legend = screen.getByRole("region", {
      name: "So lesen Sie die Belege",
    });
    for (const name of ["Belegt", "Teilweise abgedeckt", "Unbekannt"])
      expect(within(legend).getByText(name)).toBeTruthy();
    expect(legend.textContent).toMatch(/weder „kein Geldgeber“ noch/);
    // Untrusted text stays text: no markup from the API is ever executed.
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    readOnly(fetch);
  });

  it("zeigt im Detail fehlende Funding-Belege nie als „kein Geldgeber“", async () => {
    const { fetch, container } = setup();
    const view = await openWallet();
    await within(view).findByText("Ersteller laut On-Chain");
    expect(view.textContent).toMatch(
      /Keine Funding-Belege in der Wallet-Datenbank/,
    );
    expect(view.textContent).toMatch(
      /nicht der Beleg, dass es keinen Geldgeber gibt/,
    );
    expect(view.textContent).toMatch(
      /Nie bewertet: Unbekannt ist nicht risikofrei/,
    );
    expect(view.textContent).toMatch(/UNKNOWN is not risk-free\./);
    expect(view.textContent).toMatch(/Mayhem/);
    await within(view).findByText(/Keine belegte Beziehung/);
    expect(view.textContent).toMatch(
      /kein Beleg dafür, dass es keine Finanzierung gibt/,
    );
    expect(container.querySelector("script")).toBeNull();
    readOnly(fetch);
  });

  it("kennzeichnet einen synthetischen Fixture-Graphen und blättert per GET", async () => {
    const { fetch, urls } = setup(routes({ graph: graph([edge()]) }));
    const view = await openWallet();
    const graphView = await within(view).findByRole("region", {
      name: "Funding-Graph",
    });
    await within(graphView).findByText("Synthetische Fixture-Kanten");
    const table = within(graphView).getByRole("table", {
      name: "Kanten des Funding-Graphen",
    });
    expect(table.textContent).toMatch(/Fixture \(synthetisch\)/);
    expect(table.textContent).not.toMatch(/Belegt/);
    const list = screen.getByRole("region", {
      name: "Ersteller-Register: Wallets",
    });
    fireEvent.click(within(list).getByRole("button", { name: "Weiter" }));
    await vi.waitFor(() =>
      expect(urls()).toContain(
        "/api/solana/wallets?creators_only=true&limit=25&offset=25",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Nur Ersteller" }));
    await vi.waitFor(() =>
      expect(urls()).toContain(
        "/api/solana/wallets?creators_only=false&limit=25&offset=0",
      ),
    );
    readOnly(fetch);
  });

  it.each(["TIMEOUT", "CONNECTION_TIMEOUT", "BUSY"])(
    "liest einen nicht gelesenen Graphen (%s) nie als „keine Beziehung“",
    async (reason) => {
      setup(
        routes({
          graph: {
            ...graph(),
            nodes: [],
            truncated: true,
            truncation_reasons: [reason],
          },
        }),
      );
      const view = await openWallet();
      const graphView = await within(view).findByRole("region", {
        name: "Funding-Graph",
      });
      const alert = await within(graphView).findByRole("alert");
      expect(alert.textContent).toMatch(/Funding-Graph konnte nicht gelesen/);
      expect(alert.textContent).toContain(`(${reason})`);
      expect(alert.textContent).toMatch(/auch nicht, dass es keine gibt/);
      expect(screen.queryByText(/Keine belegte Beziehung/)).toBeNull();
      expect(graphView.querySelector("svg.ck-graph")).toBeNull();
    },
  );

  it("zeigt einen unlesbaren Graphen als Fehler, nie als leeren Graphen", async () => {
    setup(routes(), ["/graph"]);
    const view = await openWallet();
    const graphView = await within(view).findByRole("region", {
      name: "Funding-Graph",
    });
    expect((await within(graphView).findByRole("alert")).textContent).toMatch(
      /Funding-Graph konnte nicht gelesen werden.*HTTP 503/,
    );
    expect(screen.queryByText(/Keine belegte Beziehung/)).toBeNull();
  });

  it("macht Graph-Knoten per Tastatur auswählbar und steuert Tiefe und Richtung", async () => {
    const proven = edge({
      id: "e-proven",
      relation: "FUNDING_PROVEN",
      signature: SIGNATURE,
      finality: "FINALIZED",
      is_fixture: false,
    });
    const fee = edge({
      id: "e-fee",
      source: SERVICE,
      relation: "FEE_PAYER",
      signature: SIGNATURE,
      is_fixture: false,
    });
    const { fetch, urls } = setup(routes({ graph: graph([proven, fee]) }));
    const view = await openWallet();
    const graphView = await within(view).findByRole("region", {
      name: "Funding-Graph",
    });
    const nodes = (await within(graphView).findAllByRole("button")).filter(
      (item) => item.tagName.toLowerCase() === "g",
    );
    expect(nodes).toHaveLength(3);
    for (const node of nodes) {
      expect(node.getAttribute("tabindex")).toBe("0");
      expect(node.getAttribute("aria-label")).toMatch(/Kanten/);
    }
    const service = nodes.find(
      (node) => node.getAttribute("data-address") === SERVICE,
    );
    expect(service?.getAttribute("aria-label")).toMatch(/Dienst-Wallet/);
    const lines = graphView.querySelectorAll("g[data-relation] line");
    const byRelation = Object.fromEntries(
      [...lines].map((line) => [
        line.parentElement?.getAttribute("data-relation"),
        line.getAttribute("stroke-dasharray"),
      ]),
    );
    expect(byRelation.FUNDING_PROVEN).toBeNull();
    expect(byRelation.FEE_PAYER).toBe("8 5");
    expect(
      within(graphView).getByRole("table", {
        name: "Kanten des Funding-Graphen",
      }).textContent,
    ).toMatch(/Erstfinanzierung \(FUNDING_PROVEN\).*Belegt/);

    const target = nodes.find(
      (node) => node.getAttribute("data-address") === FUNDER,
    )!;
    expect(target.getAttribute("aria-label")).toMatch(
      /^Wallet Synt…1111, direkte Gegenpartei, 1 Kanten/,
    );
    target.focus();
    expect(document.activeElement).toBe(target);
    fireEvent.keyDown(target, { key: "Enter" });
    await vi.waitFor(() =>
      expect(urls()).toContain(`/api/solana/wallets/${FUNDER}`),
    );
    expect(detailStatus()).toContain(FUNDER);

    fireEvent.click(screen.getByRole("button", { name: "Tiefe 2" }));
    await vi.waitFor(() =>
      expect(urls()).toContain(
        `/api/solana/wallets/${FUNDER}/graph?depth=2&direction=both`,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "ein" }));
    await vi.waitFor(() =>
      expect(urls()).toContain(
        `/api/solana/wallets/${FUNDER}/graph?depth=2&direction=in`,
      ),
    );
    expect(
      screen.getByRole("button", { name: "ein" }).getAttribute("aria-pressed"),
    ).toBe("true");
    readOnly(fetch);
  });

  it("wählt auch mit der Leertaste und zeigt Kürzungsgründe", async () => {
    setup(
      routes({
        graph: graph([edge()], {
          truncated: true,
          truncation_reasons: ["MAX_NODES", `POTENTIAL_HUB:${FUNDER}`],
        }),
      }),
    );
    const view = await openWallet();
    const reasons = await within(view).findByRole("list", {
      name: "Gründe der Kürzung",
    });
    expect(reasons.textContent).toMatch(/Höchstzahl an Knoten erreicht/);
    expect(reasons.textContent).toMatch(
      /Mögliche Verteiler-Wallet bei Synt…1111/,
    );
    const node = view.querySelector(`g[data-address="${FUNDER}"]`)!;
    fireEvent.keyDown(node, { key: " " });
    await vi.waitFor(() => expect(detailStatus()).toContain(FUNDER));
  });

  it("weist eine ungültige Adresse ohne Anfrage zurück und öffnet eine gültige", async () => {
    const { fetch, urls } = setup();
    await screen.findByRole("table", { name: "Wallets" });
    const input = screen.getByRole("textbox", {
      name: "Adresse direkt öffnen",
    });
    // The area's four initial reads may still be starting when the table
    // shows; count only once all of them were sent, so the comparison below
    // measures the invalid address alone.
    await vi.waitFor(() => expect(initialReads(urls())).toBe(true));
    const before = fetch.mock.calls.length;
    fireEvent.change(input, { target: { value: "not-an-address/../status" } });
    fireEvent.click(screen.getByRole("button", { name: "Wallet öffnen" }));
    expect((await screen.findByRole("alert")).textContent).toMatch(
      /Keine gültige Solana-Adresse.*Es wurde keine Anfrage gesendet/,
    );
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(fetch.mock.calls.length).toBe(before);
    expect(urls().some((url) => url.includes("not-an-address"))).toBe(false);
    expect(screen.queryByRole("region", { name: "Wallet-Detail" })).toBeNull();

    fireEvent.change(input, { target: { value: ` ${FUNDER} ` } });
    fireEvent.keyDown(input, { key: "Enter" });
    await screen.findByRole("region", { name: "Wallet-Detail" });
    await vi.waitFor(() =>
      expect(urls()).toContain(`/api/solana/wallets/${FUNDER}`),
    );
    expect(screen.queryByText(/Keine gültige Solana-Adresse/)).toBeNull();
    readOnly(fetch);
  });

  it("hat keine Steuerung für Handel, Kauf, Verkauf, Freigabe, Signatur oder Label", async () => {
    const { fetch, container } = setup(routes({ graph: graph([edge()]) }));
    const view = await openWallet();
    await within(view).findByRole("region", { name: "Funding-Graph" });
    await within(view).findByText("Synthetische Fixture-Kanten");
    const controls = [
      ...container.querySelectorAll("button, input, select, [role=button]"),
    ]
      .map(
        (item) =>
          `${item.textContent ?? ""} ${item.getAttribute("aria-label") ?? ""}`,
      )
      .join(" ");
    expect(controls).not.toMatch(
      /buy|sell|trade|approve|sign|assess|label|confirm|order|kauf|handel|freigeb|signier|bewert|markier|melden/i,
    );
    expect(container.querySelector("form")).toBeNull();
    readOnly(fetch);
  });

  it("zeigt Analyse-Abdeckung, Kosten und Warteschlange in eingeklappten Details, ohne etwas zu starten", async () => {
    const { fetch, container } = setup();
    const panel = await screen.findByRole("region", {
      name: "Funding-Analyse",
    });
    await within(panel).findByText("Technische Zahlen der Analyse");
    for (const item of container.querySelectorAll("#wallet-analysis details"))
      expect((item as HTMLDetailsElement).open).toBe(false);
    const text = panel.textContent ?? "";
    expect(text).toMatch(/1Belegt: vollständig analysiert/);
    expect(text).toMatch(/0Teilweise abgedeckt/);
    expect(text).toMatch(/2Unbekannt: nicht analysiert/);
    expect(text).toMatch(/Bestätigte AbrechnungUnbekannt/);
    expect(text).toMatch(/simulierte Anfragen, nie an einen Provider gesendet/);
    expect(text).toMatch(
      /Budget-Ledger nicht angebunden\. Grund: Hinweis der Schnittstelle \(englisch, nicht übersetzt\): no budget credentials/,
    );
    expect(
      within(panel).getByRole("table", { name: "Kostenmodell der Analyse" })
        .textContent,
    ).toMatch(/4\.275/);
    const queue = await within(panel).findByRole("table", {
      name: "Warteschlange der Analyse",
    });
    expect(queue.textContent).toMatch(/NOT_ANALYSED, VERIFIED_CREATOR/);
    expect(
      within(panel).getByRole("button", { name: "Warteschlange: weiter" }),
    ).toHaveProperty("disabled", true);
    readOnly(fetch);
  });

  it("zählt einen gestoppten Abruf als Versuch, nie als Analyse", async () => {
    const stopped = {
      ...ANALYSIS,
      analysed: 0,
      analysed_eligible: 0,
      not_analysed: 3,
      coverage: { ANALYSIS_PENDING: 1 },
      progress: {
        scope: "ELIGIBLE_CREATORS",
        eligible: 3,
        selected: 25,
        attempted: 1,
        analysed: 0,
        analysed_empty_history: 0,
        partially_analysed: 0,
        stopped: 1,
        pending: 3,
        unavailable: 0,
        budget_exhausted: 0,
        note: "Attempted: a request was sent for the wallet.",
      },
      runs: [
        {
          run_id: "r-legacy",
          profile: "LEAN_PILOT",
          status: "STOPPED",
          stop_reason: "PROVIDER_DATE_MISSING",
          started_at: "2026-12-08T12:11:11+00:00",
          finished_at: null,
          is_fixture: false,
          summary: {
            planned: 25,
            attempted: 1,
            analysed: 0,
            summary_version: 1,
          },
        },
        {
          run_id: "r-running",
          profile: "LEAN_PILOT",
          status: "RUNNING",
          stop_reason: null,
          started_at: "2026-12-09T13:00:00+00:00",
          finished_at: null,
          is_fixture: false,
          summary: {},
        },
        {
          run_id: "r-current",
          profile: "LEAN_PILOT",
          status: "FINISHED",
          stop_reason: null,
          started_at: "2026-12-09T12:00:00+00:00",
          finished_at: null,
          is_fixture: true,
          summary: {
            planned: 25,
            attempted: 25,
            analysed: 24,
            partially_analysed: 1,
            not_reached: 0,
            summary_version: 3,
          },
        },
      ],
    };
    setup(routes({ analysis: stopped }));
    const panel = await screen.findByRole("region", {
      name: "Funding-Analyse",
    });
    const text = (await within(panel).findByText(/Versucht:/)).textContent;
    expect(text).toMatch(
      /Versucht: 1, davon gestoppt: 1\. Ein gestoppter Abruf zählt als Versuch, nie als Analyse/,
    );
    expect(panel.textContent).toMatch(/0Belegt: vollständig analysiert/);
    expect(panel.textContent).toMatch(/3Unbekannt: nicht analysiert/);
    expect(panel.textContent).not.toMatch(/1Belegt: vollständig analysiert/);
    const runs = within(panel).getByRole("list", { name: "Analyse-Läufe" });
    expect(runs.textContent).toMatch(
      /Gestoppt · PROVIDER_DATE_MISSING · geplant 25 · versucht 1 · vollständig analysiert 0 \(alte Zusammenfassung, Version 1\)/,
    );
    expect(runs.textContent).toMatch(
      /geplant 25 · versucht 25 · vollständig analysiert 24 · teilweise 1 · nicht erreicht 0 · Fixture \(synthetisch\)/,
    );
    expect(runs.textContent).not.toMatch(/planned|attempted|legacy/);
    const running = within(runs)
      .getAllByRole("listitem")
      .find((item) => item.textContent?.includes("Läuft"));
    expect(running?.textContent).not.toMatch(/geplant|alte Zusammenfassung/);
  });

  it("hält teilweise gelesene Historien von analysierten getrennt (LIVE02-Form)", async () => {
    const live02 = {
      ...ANALYSIS,
      eligible_creators: 124,
      analysed: 0,
      partially_analysed: 5,
      analysed_eligible: 0,
      partially_analysed_eligible: 4,
      not_analysed: 120,
      coverage: { HISTORY_PARTIAL: 5 },
      progress: {
        scope: "ELIGIBLE_CREATORS",
        eligible: 124,
        selected: 25,
        attempted: 4,
        analysed: 0,
        analysed_empty_history: 0,
        partially_analysed: 4,
        stopped: 2,
        pending: 120,
        unavailable: 0,
        budget_exhausted: 0,
        note: "Eligible creators over all runs.",
      },
      addresses: {
        scope: "EVERY_ANALYSED_ADDRESS",
        attempted: 5,
        analysed: 0,
        analysed_empty_history: 0,
        partially_analysed: 5,
        funders_followed: 1,
      },
      runs: [
        {
          run_id: "r-live02",
          profile: "LEAN_PILOT",
          status: "STOPPED",
          stop_reason: "PROVIDER_RATE_LIMITED",
          started_at: "2026-12-08T16:02:46+00:00",
          finished_at: null,
          is_fixture: false,
          summary: {
            planned: 25,
            attempted: 5,
            analysed: 0,
            partially_analysed: 5,
            not_reached: 21,
            summary_version: 2,
            recounted_from: 2,
          },
        },
      ],
    };
    setup(routes({ analysis: live02 }));
    const panel = await screen.findByRole("region", {
      name: "Funding-Analyse",
    });
    await within(panel).findByText("Technische Zahlen der Analyse");
    const text = panel.textContent ?? "";
    expect(text).toMatch(/0Belegt: vollständig analysiert/);
    expect(text).toMatch(/4Teilweise abgedeckt/);
    expect(text).toMatch(/120Unbekannt: nicht analysiert/);
    expect(text).toMatch(/Alle analysierten Adressen/);
    expect(text).toMatch(/Verfolgte Geldgeber1/);
    expect(text).toMatch(
      /Teilweise abgedeckt: Historie unterbrochen 5 HISTORY_PARTIAL/,
    );
    const figures = screen.getByRole("region", {
      name: "Ersteller-Register",
    });
    expect(figures.textContent).toMatch(
      /0 \/ 124Ersteller vollständig analysiert.*Teilweise abgedeckt: 4 · Unbekannt \(nicht analysiert\): 120/,
    );
    const runs = within(panel).getByRole("list", { name: "Analyse-Läufe" });
    expect(runs.textContent).toMatch(
      /PROVIDER_RATE_LIMITED · geplant 25 · versucht 5 · vollständig analysiert 0 · teilweise 5 · nicht erreicht 21 \(Zusammenfassung v2, neu gezählt\)/,
    );
  });

  it("zeigt Funding-Abdeckung, Unbekannt-Gründe und Markierungen, ohne etwas Betrug zu nennen", async () => {
    setup(routes({ funding: funding(WALLET, [fundingEdge()]) }));
    const view = await openWallet();
    const history = await within(view).findByRole("region", {
      name: "Funding-Historie",
    });
    await within(history).findByText(/Teilweise abgedeckt: ältere Historie/);
    const text = history.textContent ?? "";
    expect(text).toMatch(/\(HISTORY_TRUNCATED\)/);
    expect(text).toMatch(/Erste gelistete FinanzierungUnbekannt/);
    expect(text).toMatch(
      /Ursprüngliche FinanzierungNicht verifiziert Grund: Vollständigkeit des Provider-Archivs nicht geprüft/,
    );
    expect(text).toMatch(/Einzahlungen bei Nullsaldo1/);
    expect(
      within(history).getByRole("list", { name: "Gründe für Unbekannt" })
        .textContent,
    ).toMatch(/only a complete history can name it/);
    expect(text).toMatch(/markiert: Verbunden mit markierter Wallet/);
    expect(text).toMatch(/Beziehung, kein Betrugsbeweis/);
    expect(text).toMatch(/Synthetische Fixture-Daten/);
    const incoming = within(history).getByRole("table", {
      name: "Eingehende Kanten",
    });
    expect(incoming.textContent).toMatch(/Fixture \(synthetisch\)/);
    expect(incoming.textContent).not.toMatch(/Belegt/);
    expect(text).toMatch(/Ausgehende Kanten: keine Kante/);
    const visible = text
      .replaceAll("kein Betrugsbeweis", "")
      .replace("relation, not proof of fraud", "");
    expect(visible).not.toMatch(/Betrug|fraud|Betrüger/i);
  });

  it("belegt eine echte Kante nur mit Signatur und Finalität", async () => {
    const real = fundingEdge({
      signature: SIGNATURE,
      is_fixture: false,
      counterparty_risk: null,
    });
    const unsigned = fundingEdge({
      relation: "SOL_TRANSFER",
      is_fixture: false,
      counterparty_risk: null,
    });
    setup(routes({ funding: funding(WALLET, [real, unsigned]) }));
    const view = await openWallet();
    const incoming = await within(view).findByRole("table", {
      name: "Eingehende Kanten",
    });
    const rows = within(incoming).getAllByRole("row").slice(1);
    expect(rows[0].textContent).toMatch(
      /Synt…1111.*Erstfinanzierung.*Finalisiert.*Belegt/,
    );
    expect(rows[1].textContent).toMatch(/keine.*Unbekannt: ohne Signatur/);
  });

  it("sagt, wenn die Funding-Historie nicht gelesen werden kann", async () => {
    setup(routes(), ["/funding"]);
    const view = await openWallet();
    const history = await within(view).findByRole("region", {
      name: "Funding-Historie",
    });
    expect((await within(history).findByRole("alert")).textContent).toMatch(
      /Funding-Historie konnte nicht gelesen werden/,
    );
    expect(screen.queryByText(/Erste gelistete Finanzierung/)).toBeNull();
  });

  it("zeigt eine nicht erfasste Adresse als Unbekannt, nicht als unauffällig", async () => {
    const table = routes().filter(
      ([prefix]) => prefix !== `solana/wallets/${FUNDER}`,
    );
    const { urls } = setup(table);
    await screen.findByRole("table", { name: "Wallets" });
    const input = screen.getByRole("textbox", {
      name: "Adresse direkt öffnen",
    });
    fireEvent.change(input, { target: { value: FUNDER } });
    fireEvent.click(screen.getByRole("button", { name: "Wallet öffnen" }));
    const view = await screen.findByRole("region", { name: "Wallet-Detail" });
    expect(
      (await within(view).findByText(/nicht als Wallet erfasst/)).parentElement
        ?.textContent,
    ).toMatch(/Unbekannt, keine Entwarnung/);
    await within(view).findByRole("region", { name: "Funding-Historie" });
    expect(urls()).toContain(`/api/solana/wallets/${FUNDER}/funding`);
  });

  it("trennt Register, Trader-Adressen und eindeutige Adressen und zählt nichts doppelt", async () => {
    const { fetch } = setup();
    const figures = await screen.findByRole("region", { name: "Kennzahlen" });
    await within(figures).findByText("1.835");
    const text = figures.textContent ?? "";
    expect(text).toMatch(/472Registrierte Wallets/);
    expect(text).toMatch(/1\.835Trader-Adressen/);
    expect(text).toMatch(/2\.296Eindeutige Adressen gesamt/);
    expect(text).toMatch(/11 in beiden, einmal gezählt/);
    expect(text).toMatch(/328Auswertbar/);
    expect(text).toMatch(/2Ausreichende Datenbasis/);
    await vi.waitFor(() =>
      expect(figures.textContent).toMatch(
        /8 \/ 130Vollständig bearbeitete Historien/,
      ),
    );
    expect(figures.textContent).toMatch(/davon 11 durch Anreicherung ergänzt/);
    await vi.waitFor(() =>
      expect(figures.textContent).toMatch(/11Geschlossene Lücken/),
    );
    const imported = screen.getByRole("region", {
      name: "Trade-Aufzeichnungen: Import und Datenqualität",
    });
    await within(imported).findByText(/Provider-Aufrufe des Offline-Imports/);
    expect(imported.textContent).toMatch(
      /Provider-Aufrufe des Offline-Imports0/,
    );
    expect(imported.textContent).toMatch(/keine Profitabilitätsbewertung/);
    expect(imported.textContent).toMatch(
      /21\.515 fehlgeschlagene Transaktionen/,
    );
    // The top-10 list is gone: the trader table pages through every address.
    expect(imported.textContent).not.toMatch(/Aktivste Wallets/);
    readOnly(fetch);
  });

  it("blättert, sucht, filtert und sortiert alle Trader-Wallets und öffnet das Detail", async () => {
    const { fetch, urls } = setup();
    const panel = await screen.findByRole("region", { name: "Trader-Wallets" });
    const table = await within(panel).findByRole("table", {
      name: "Trader-Wallets",
    });
    expect(table.textContent).toMatch(/75 \(40\/35\)/);
    expect(table.textContent).toMatch(/40 % \(n = 25\)/);
    expect(table.textContent).toContain("bot-ähnlich");
    expect(table.textContent).toContain("unbekannt"); // PnL without a basis
    expect(table.textContent).not.toMatch(/0,0000 SOL/);
    expect(panel.textContent).toMatch(
      /Seite 1 von 74 · Einträge 1–25 von 1\.835/,
    );
    expect(panel.textContent).toContain("sie bewertet keine Wallet");
    fireEvent.click(within(panel).getByRole("button", { name: "Weiter" }));
    await vi.waitFor(() =>
      expect(
        urls().some(
          (url) =>
            url.startsWith("/api/solana/wallets/trades/wallets?") &&
            url.includes("offset=25"),
        ),
      ).toBe(true),
    );
    fireEvent.change(
      within(panel).getByRole("combobox", { name: "Sortierung" }),
      {
        target: { value: "hit_rate" },
      },
    );
    fireEvent.change(
      within(panel).getByRole("combobox", { name: "Datenqualität" }),
      { target: { value: "SUFFICIENT" } },
    );
    fireEvent.change(within(panel).getByRole("combobox", { name: "Rolle" }), {
      target: { value: "REGISTERED" },
    });
    await vi.waitFor(() =>
      expect(
        urls().some(
          (url) =>
            url.includes("trader_sort=hit_rate") &&
            url.includes("trader_quality=SUFFICIENT") &&
            url.includes("trader_role=REGISTERED") &&
            url.includes("offset=0"),
        ),
      ).toBe(true),
    );
    const input = within(panel).getByRole("searchbox", {
      name: "Adresse suchen",
    });
    const before = fetch.mock.calls.length;
    fireEvent.change(input, { target: { value: "0OIl/../status" } });
    fireEvent.click(within(panel).getByRole("button", { name: "Suchen" }));
    expect((await within(panel).findByRole("alert")).textContent).toMatch(
      /Es wurde keine Anfrage gesendet/,
    );
    expect(fetch.mock.calls.length).toBe(before);
    fireEvent.change(input, { target: { value: WALLET.slice(0, 6) } });
    fireEvent.keyDown(input, { key: "Enter" });
    await vi.waitFor(() =>
      expect(
        urls().some((url) => url.includes(`q=${WALLET.slice(0, 6)}`)),
      ).toBe(true),
    );
    fireEvent.click(
      within(
        await within(panel).findByRole("table", { name: "Trader-Wallets" }),
      ).getByRole("button", { name: /im Detail öffnen/ }),
    );
    const view = await screen.findByRole("region", { name: "Wallet-Detail" });
    await within(view).findByRole("region", { name: "Trade-Historie" });
    readOnly(fetch);
  });

  it("wertet eine unbekannte Kostenbasis nie als 0 und nennt fehlende Gebühren", async () => {
    setup();
    const view = await openWallet();
    const trades = await within(view).findByRole("region", {
      name: "Trade-Historie",
    });
    await within(trades).findByText(/kein beobachteter Kauf zugeordnet/);
    expect(trades.textContent).toContain("Unbekannt");
    expect(trades.textContent).not.toMatch(/Beobachtete realisierte PnL0,0000/);
    expect(trades.textContent).toMatch(
      /1,5000 SOL mit unbekannter Kostenbasis, nicht gewertet/,
    );
    expect(trades.textContent).toContain(
      "Netzwerk-, Priority- und Tip-Gebühren nicht erfasst",
    );
    expect(trades.textContent).toContain(
      "Unvollständig: Verkäufe ohne beobachteten Kauf",
    );
    expect(trades.textContent).toContain("stream-paper-pilot-13");
  });

  it("sagt, wenn die Trade-Historie fehlt (Schema nicht migriert)", async () => {
    const reason = {
      available: false,
      reason: "WALLET_SCHEMA_BELOW_4: migration not applied",
    };
    setup(routes({ trades: reason, walletTrades: reason, traders: reason }));
    for (const name of [
      "Kennzahlen",
      "Trade-Aufzeichnungen: Import und Datenqualität",
    ]) {
      const panel = await screen.findByRole("region", { name });
      await within(panel).findByText(/Trade-Historie nicht verfügbar/);
      expect(panel.textContent).toContain("WALLET_SCHEMA_BELOW_4");
    }
    const table = await screen.findByRole("region", { name: "Trader-Wallets" });
    await within(table).findByText(/Trader-Wallets nicht verfügbar/);
    expect(table.textContent).toContain("WALLET_SCHEMA_BELOW_4");
  });

  it("zeigt den Wallet-Controller mit Fortschritt, Pausegrund, Qualität und Credits", async () => {
    setup();
    const panel = await screen.findByRole("region", {
      name: "Wallet-Controller",
    });
    await within(panel).findByText("Pausiert: Tagesbudget aufgebraucht");
    expect(panel.textContent).toContain("Tagesgrenze der Serie erreicht");
    expect(panel.textContent).toContain("BUDGET:SERIES_DAY");
    expect(panel.textContent).toMatch(/7 \/ 20Wallets fertig bearbeitet/);
    expect(panel.textContent).toContain("13 in der Warteschlange");
    expect(panel.textContent).toMatch(
      /28 \/ 130Aufgaben \(Wallet × Mint\) erledigt/,
    );
    expect(panel.textContent).toContain("gesamt 571 reserviert in 62 Abfragen");
    expect(panel.textContent).toContain("280Heute reservierte Credits");
    expect(panel.textContent).toContain("(geplant, nicht bestätigt)");
    expect(panel.textContent).toContain("Lebenszeichen");
    expect(panel.textContent).not.toMatch(/audit of every request/);
    expect(panel.textContent).toContain("1 fehlgeschlagene");
    expect(panel.textContent).toContain("MISSING_COST_BASIS");
    expect(
      within(panel).queryByRole("button", { name: /start|stopp|kauf/i }),
    ).toBeNull();
  });

  it("nennt einen stummen Controller und ein fehlendes Schema", async () => {
    setup(
      routes({
        enrichment: {
          ...ENRICHMENT,
          controller: { ...ENRICHMENT.controller, state: "NOT_REPORTING" },
        },
      }),
    );
    const panel = await screen.findByRole("region", {
      name: "Wallet-Controller",
    });
    await within(panel).findByText("Meldet sich nicht (Status veraltet)");
    cleanup();
    setup(
      routes({
        enrichment: {
          available: false,
          reason: "WALLET_SCHEMA_BELOW_5: migration not applied",
        },
      }),
    );
    const missing = await screen.findByRole("region", {
      name: "Wallet-Controller",
    });
    await within(missing).findByText(/Controller-Status nicht verfügbar/);
    expect(missing.textContent).toContain("WALLET_SCHEMA_BELOW_5");
  });

  it("misst nur Live-Durchläufe und nennt nicht lesbare Transaktionen nach Ursache", async () => {
    setup();
    const panel = await screen.findByRole("region", {
      name: "Wallet-Controller",
    });
    const rules = await within(panel).findByRole("table", {
      name: "Live-Durchläufe nach Regelwerk",
    });
    expect(rules.textContent).toMatch(/Erste Regeln/);
    expect(rules.textContent).toMatch(/1179904522unbekannt5,811,1 %0/);
    expect(rules.textContent).toContain("unbekannt"); // no closed gap yet
    expect(panel.textContent).toMatch(
      /20 angereicherte Wallets: 2 mit besserer Kostenbasis, 11 Verkäufe ohne Kauf zugeordnet/,
    );
    expect(panel.textContent).toMatch(/vorher 2 · nachher 3 Wallets/);
    expect(panel.textContent).toMatch(
      /Transaktionsversion 1, noch nicht erneut gelesen: 12/,
    );
    expect(panel.textContent).toMatch(
      /PumpSwap-AMM-Trade \(nicht dekodiert\): 5/,
    );
    expect(panel.textContent).toContain("Simulationen werden hier nie gezählt");
  });

  it("lässt die Trade-Pfade durch den Proxy, nur lesend und mit geprüfter Abfrage", () => {
    const toTarget = (path: string) => {
      const [route, query = ""] = path.split("?");
      return solanaTarget(
        route.split("/"),
        new URLSearchParams(query),
        "http://127.0.0.1:8103",
      );
    };
    expect(toTarget("wallets/trades/summary")?.pathname).toBe(
      "/api/solana/wallets/trades/summary",
    );
    const detail = toTarget(walletTradesPath(WALLET));
    expect(detail?.pathname).toBe(`/api/solana/wallets/${WALLET}/trades`);
    expect(detail?.searchParams.get("limit")).toBe("25");
    expect(toTarget("wallets/trades")).toBeNull();
    expect(toTarget("wallets/trades/import")).toBeNull();
    expect(toTarget("wallets/enrichment")?.pathname).toBe(
      "/api/solana/wallets/enrichment",
    );
    expect(toTarget("wallets/enrichment/start")).toBeNull();
    expect(toTarget("wallets/enrichment/measurement")?.pathname).toBe(
      "/api/solana/wallets/enrichment/measurement",
    );
    const traders = toTarget(
      tradersPath({
        q: WALLET.slice(0, 6),
        sort: "pnl",
        descending: false,
        quality: "EVALUABLE",
        role: "BOT_LIKE",
        offset: 50,
        limit: 25,
      }),
    );
    expect(traders?.pathname).toBe("/api/solana/wallets/trades/wallets");
    expect(Object.fromEntries(traders?.searchParams ?? [])).toEqual({
      q: WALLET.slice(0, 6),
      trader_sort: "pnl",
      order: "asc",
      trader_quality: "EVALUABLE",
      trader_role: "BOT_LIKE",
      trader_status: "ALL",
      offset: "50",
      limit: "25",
    });
    // Values outside the trader table's own sets are dropped, never passed on.
    const dropped = toTarget(
      "wallets/trades/wallets?trader_sort=profit&trader_quality=BEST&trader_role=ADMIN&trader_status=RICH&order=up&q=0OIl",
    );
    expect([...(dropped?.searchParams.keys() ?? [])]).toEqual([]);
    // The launch filters keep their own value sets.
    expect(
      toTarget("launches?sort=trades")?.searchParams.get("sort"),
    ).toBeNull();
    expect(
      tradersPath({
        q: "../x",
        sort: "trades",
        descending: true,
        quality: "ALL",
        role: "ALL",
        offset: -5,
        limit: 500,
      }),
    ).toBe(
      "wallets/trades/wallets?trader_sort=trades&order=desc&trader_quality=ALL&trader_role=ALL&trader_status=ALL&offset=0&limit=100",
    );
    expect(toTarget(`wallets/${WALLET}/trades/x`)).toBeNull();
    expect(toTarget("wallets/not-an-address!/trades")).toBeNull();
  });

  it("zeigt den Wallet-Betrieb: Discovery, Analyse, Herzschlag, Wachstum und nur echte Verlaufstage", async () => {
    const { fetch } = setup();
    const panel = await screen.findByRole("region", { name: "Wallet-Betrieb" });
    expect(
      await within(panel).findByText("Aktiv: beobachtet Märkte"),
    ).toBeTruthy();
    expect(
      within(panel).getByText(
        /Wartet auf neue Arbeit · keine neuen Kandidaten/,
      ),
    ).toBeTruthy();
    expect(within(panel).getByText(/vor 2\d s/)).toBeTruthy();
    expect(within(panel).getByText(/· Live-Stream$/)).toBeTruthy();
    expect(
      within(panel).getByText(
        /123 reserviert · 9 geschätzt · abgerechnet unbekannt/,
      ),
    ).toBeTruthy();
    expect(within(panel).getByText("14 / 1.849 / 1.849")).toBeTruthy();
    const history = within(panel).getByRole("table", {
      name: "Verlauf je UTC-Tag",
    });
    const days = within(history)
      .getAllByRole("row")
      .slice(1)
      .map((row) => row.querySelector("td")?.textContent);
    expect(days).toEqual(["2026-12-25", "2026-12-27"]); // no 26th invented
    expect(panel.textContent).not.toMatch(/Keine Live-Verbindung/);
    readOnly(fetch);
  });

  it("nennt eine Serie ohne Discovery-Freigabe als nicht aktiv und einen stummen Controller als veraltet", async () => {
    setup(
      routes({
        operation: {
          ...OPERATION,
          controller: {
            ...OPERATION.controller,
            state: "NOT_REPORTING",
            reporting: false,
          },
          discovery: null,
        },
      }),
    );
    const panel = await screen.findByRole("region", { name: "Wallet-Betrieb" });
    expect(
      await within(panel).findByText(
        /Nicht aktiv \(laufende Serie ohne Discovery-Freigabe\)/,
      ),
    ).toBeTruthy();
    expect(
      within(panel).getByText(/Meldet sich nicht \(Status veraltet\)/),
    ).toBeTruthy();
  });

  it("zeigt den Dauerbetrieb oben: Bestand, Lebenszyklus, Herkunft, Effizienz und nie geschätzte Abrechnung", async () => {
    const { fetch } = setup(
      routes({
        operation: {
          ...OPERATION,
          schema: 8,
          controller: {
            ...OPERATION.controller,
            series_id: "RH_WALLET_OPERATION_01",
            mode: "PERMANENT",
            recoveries: 2,
          },
          operation: PERMANENT,
          discovery_budget: {
            ...OPERATION.discovery_budget,
            estimated_today: "740.000",
          },
        },
      }),
    );
    const panel = await screen.findByRole("region", { name: "Wallet-Betrieb" });
    expect(
      await within(panel).findByText(
        /RH_WALLET_OPERATION_01 · unbefristet, jederzeit widerrufbar/,
      ),
    ).toBeTruthy();
    expect(within(panel).getByText("Wallet-Bestand")).toBeTruthy();
    expect(within(panel).getByText("2.452")).toBeTruthy();
    expect(
      within(panel).getByText(/2 automatische Wiederanläufe/),
    ).toBeTruthy();
    expect(within(panel).getByText("226 / 45")).toBeTruthy();
    expect(within(panel).getByText("11,7")).toBeTruthy();
    expect(within(panel).getByText("15 %")).toBeTruthy();
    const lifecycle = within(panel).getByRole("table", {
      name: /Lebenszyklus der Wallets/,
    });
    expect(within(lifecycle).getByText("Ausreichend belegt")).toBeTruthy();
    expect(within(lifecycle).getByText("Technisch blockiert")).toBeTruthy();
    const origin = within(panel).getByRole("table", {
      name: /Wachstum nach Herkunft/,
    });
    expect(within(origin).getByText("2026-12-26")).toBeTruthy();
    expect(panel.textContent).toMatch(
      /abgerechnet unbekannt \(nennt der Anbieter\)/,
    );
    expect(panel.textContent).toMatch(/47 nicht unterstützt/);
    // "740.000" from the API is 740 credits, never shown as 740 thousand.
    expect(panel.textContent).toMatch(/· 740 geschätzt ·/);
    expect(panel.textContent).not.toMatch(/740\.000/);
    expect(panel.textContent).not.toMatch(/Keine Live-Verbindung/);
    readOnly(fetch);
  });

  it("zeigt Tempo, Methoden aus dem Ledger, PumpSwap-Abdeckung, Autostart und eine Abrechnungswarnung (Schema 9)", async () => {
    const now = Date.now();
    const { fetch } = setup(
      routes({
        operation: {
          ...OPERATION,
          schema: 9,
          controller: {
            ...OPERATION.controller,
            series_id: "RH_WALLET_OPERATION_01",
            mode: "PERMANENT",
            last_fault: {
              reason: "CLOCK_UNAVAILABLE:SNTP_NO_VALID_ANSWER",
              at: new Date(now - 3_600_000).toISOString(),
            },
            supervisor: {
              kind: "LAUNCHD",
              label: "com.rh-agents.wallet-operation",
              restarts: 1,
              hold: null,
            },
            billing: {
              policy: "NONE",
              policy_reason: null,
              policy_id: "RH_BILLING_RENEWAL_01",
              running: "2026-12-06/2027-01-06",
              running_ends_at: "2027-01-06T00:00:00+00:00",
              days_left: 3.2,
              next_registered: null,
              verification: "NOT_VERIFIED_BY_PROVIDER",
            },
          },
          operation: {
            ...PERMANENT,
            windows: {
              days: 7,
              count: 2,
              running: 1,
              completed: 1,
              requests_today: 591,
              reserved_today: 2661,
              failed_today: 0,
              by_method: {
                getMultipleAccounts: {
                  requests: 361,
                  reserved: 361,
                  expected: 361,
                  failed: 0,
                  billed: null,
                },
                getTransaction: {
                  requests: 198,
                  reserved: 1980,
                  expected: 198,
                  failed: 0,
                  billed: null,
                },
              },
              avoided: { accounts_reused: 12, transactions_known: 30 },
              recent: [
                {
                  window_id: "RH_WALLET_OPERATION_01_W2026122707",
                  state: "CONSUMED",
                  issued_at: new Date(now - 7_200_000).toISOString(),
                  finished_at: new Date(now - 5_400_000).toISOString(),
                  credit_limit: 1330,
                  request_limit: 1330,
                  requests: 210,
                  reserved: 1330,
                  failed_requests: 0,
                  credit_use: 1,
                  request_use: 0.158,
                  stop_reason: "BUDGET:APPROVAL_EXHAUSTED",
                  pass_revision: "wi-enrich-pass-v3",
                },
              ],
              basis: "ledger",
            },
            speed: {
              days: 3,
              finished: 89,
              items_per_day: 29.7,
              open_items: 1087,
              oldest_pending_at: new Date(now - 2 * 86_400_000).toISOString(),
              days_to_clear: 36.6,
              analysed_by_day: [{ day: "2026-12-26", items: 81 }],
              items_finished_7d: 120,
              wallets_admitted_7d: 400,
              wallets_completed_7d: 20,
              queue_net_growth_7d: 380,
              keeping_pace: "FALLING_BEHIND",
              new_wallets: { today: 14, h24: 638, d7: 2452, d30: 2452 },
            },
            pumpswap: {
              program: "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
              decoder: "pump-amm-v1",
              trades: 35,
              unsupported: 11,
              coverage: 0.761,
            },
          },
        },
      }),
    );
    const panel = await screen.findByRole("region", { name: "Wallet-Betrieb" });
    expect(await within(panel).findByText("Fällt zurück")).toBeTruthy();
    expect(within(panel).getByText("14 / 638 / 2.452 / 2.452")).toBeTruthy();
    expect(within(panel).getByText("36,6 Tage")).toBeTruthy();
    expect(within(panel).getByText("76,1 %")).toBeTruthy();
    expect(within(panel).getByText("591 / 2.661")).toBeTruthy();
    const methods = within(panel).getByRole("table", {
      name: /Anfragen und Credits je Methode/,
    });
    expect(within(methods).getByText("Konten lesen")).toBeTruthy();
    expect(within(methods).getByText("1.980")).toBeTruthy();
    expect(within(methods).getAllByText("unbekannt").length).toBe(2);
    const recent = within(panel).getByRole("table", {
      name: "Letzte Analysefenster",
    });
    expect(within(recent).getByText(/210 \/ 1\.330/)).toBeTruthy();
    expect(panel.textContent).toMatch(/launchd aktiv/);
    expect(panel.textContent).toMatch(/Zeitquelle nicht erreichbar/);
    expect(panel.textContent).toMatch(/nächste noch nicht eingetragen/);
    expect(panel.textContent).toMatch(/Token-Programm wiederverwendet: 12/);
    const billing = within(panel)
      .getByText(/läuft 2026-12-06\/2027-01-06/)
      .closest("[data-evidence]");
    expect(billing?.getAttribute("data-evidence")).toBe("missing");
    readOnly(fetch);
  });

  it("filtert Trader nach Status per GET und zeigt neue Wallets sofort an", async () => {
    const fresh = {
      ...TRADER,
      first_known_at: new Date().toISOString(),
      analysis_state: "QUEUED",
      bot_flags: [],
    };
    const { fetch, urls } = setup(
      routes({ traders: { ...TRADERS, total: 1, rows: [fresh] } }),
    );
    const table = await screen.findByRole("table", { name: "Trader-Wallets" });
    expect(within(table).getByText("neu")).toBeTruthy();
    expect(within(table).getByText("in Warteschlange")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Status"), {
      target: { value: "PENDING" },
    });
    await screen.findByRole("table", { name: "Trader-Wallets" });
    const sent = urls().filter((url) => url.includes("trades/wallets"));
    expect(sent.at(-1)).toContain("trader_status=PENDING");
    fireEvent.change(screen.getByLabelText("Status"), {
      target: { value: "REFRESH_DUE" },
    });
    await screen.findByRole("table", { name: "Trader-Wallets" });
    expect(
      urls()
        .filter((url) => url.includes("trades/wallets"))
        .at(-1),
    ).toContain("trader_status=REFRESH_DUE");
    expect(toTargetOperation()?.pathname).toBe("/api/solana/wallets/operation");
    readOnly(fetch);
  });
});

function toTargetOperation() {
  return solanaTarget(["wallets", "operation"], new URLSearchParams());
}
