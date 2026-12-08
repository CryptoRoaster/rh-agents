import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { WalletIntelligencePanel } from "@/components/solana/wallet-intelligence";
import {
  isSolanaAddress,
  riskTone,
  solanaTarget,
  walletsPath,
} from "@/lib/solana";

// Labelled UI fixture: synthetic addresses and values for component tests only.
const BASE = "http://127.0.0.1:8100";
const WALLET = "Synthetic1111111111111111111111111111111111";
const FUNDER = "SyntheticFunder11111111111111111111111111111";
const MINT = "SyntheticMint1111111111111111111111111111111";

function summary(overrides: Record<string, unknown> = {}) {
  return {
    available: true,
    rules_version: "wi-v1",
    wallets: { total: 2, by_kind: { SIGNING_KEY: 1, PDA: 1 } },
    roles: { CURVE_CREATOR: 1 },
    creators: {
      verified_onchain: 1,
      creator_field_is_pda: 1,
      claimed_by_provider: 1,
      provider_claim_only: 0,
      repeat_verified: 0,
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
    funding_edges: { real: 0, fixture: 0 },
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

function detail(edges: unknown[] = []) {
  return {
    address: WALLET,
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
        creator_onchain: WALLET,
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

const FIXTURE_EDGE = {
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
};

function respond(routes: [string, unknown][]) {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    const hit = routes.find(([prefix]) => url.includes(prefix));
    if (hit === undefined) return new Response("{}", { status: 503 });
    return new Response(JSON.stringify(hit[1]), { status: 200 });
  });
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

function funding(edges: unknown[] = []) {
  return {
    address: WALLET,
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

const FLAGGED_EDGE = {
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
};

function routes(edges: unknown[] = []): [string, unknown][] {
  return [
    ["solana/wallets/summary", summary()],
    ["solana/wallets/analysis/queue", QUEUE],
    ["solana/wallets/analysis", ANALYSIS],
    [`solana/wallets/${WALLET}/funding`, funding()],
    [
      `solana/wallets/${WALLET}/graph`,
      {
        root: WALLET,
        depth: 1,
        nodes: edges.length
          ? [
              { address: WALLET, depth: 0, service: false, expanded: true },
              { address: FUNDER, depth: 1, service: false, expanded: false },
            ]
          : [{ address: WALLET, depth: 0, service: false, expanded: true }],
        edges,
        truncated: false,
        truncation_reasons: [],
      },
    ],
    [`solana/wallets/${WALLET}`, detail(edges)],
    ["solana/wallets?", { items: [ROW], limit: 25, offset: 0, has_more: true }],
  ];
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("wallet intelligence proxy boundary", () => {
  it("allows only the read-only wallet paths with valid addresses", () => {
    const empty = new URLSearchParams();
    for (const path of [
      ["wallets"],
      ["wallets", "summary"],
      ["wallets", WALLET],
      ["wallets", WALLET, "graph"],
      ["wallets", WALLET, "funding"],
      ["wallets", "analysis"],
      ["wallets", "analysis", "queue"],
      ["wallet-incidents"],
    ])
      expect(solanaTarget(path, empty, BASE)).not.toBeNull();
    for (const path of [
      ["wallets", "not-an-address"],
      ["wallets", "0OIl" + WALLET.slice(4)],
      ["wallets", WALLET, "assess"],
      ["wallets", WALLET, "graph", "x"],
      ["wallets", WALLET, "funding", "run"],
      ["wallets", "analysis", "start"],
      ["wallets", "analysis", "queue", "1"],
      ["wallet-incidents", "1"],
      ["wallets", "..", "status"],
    ])
      expect(solanaTarget(path, empty, BASE)).toBeNull();
  });

  it("forwards only validated wallet query values", () => {
    const good = solanaTarget(
      ["wallets", WALLET, "graph"],
      new URLSearchParams(
        "depth=2&direction=in&as_of=2026-12-07T12:00:00Z&evil=1",
      ),
      BASE,
    );
    expect(Object.fromEntries(good!.searchParams)).toEqual({
      depth: "2",
      direction: "in",
      as_of: "2026-12-07T12:00:00Z",
    });
    const bad = solanaTarget(
      ["wallets"],
      new URLSearchParams(
        "depth=3&direction=sideways&as_of=2026-12-07T12:00:00&role=WHALE&kind=EXCHANGE&creators_only=yes",
      ),
      BASE,
    );
    expect([...bad!.searchParams]).toEqual([]);
    expect(walletsPath(true, 25)).toBe(
      "wallets?creators_only=true&limit=25&offset=25",
    );
    expect(isSolanaAddress(WALLET)).toBe(true);
    expect(isSolanaAddress(`${WALLET}/graph`)).toBe(false);
    expect(riskTone("CONFIRMED_RUG")).toBe("red");
    expect(riskTone(undefined)).toBe("slate");
  });
});

describe("wallet intelligence panel", () => {
  it("says so when the wallet memory is not configured", async () => {
    vi.stubGlobal(
      "fetch",
      respond([
        [
          "solana/wallets/summary",
          { available: false, reason: "NOT_CONFIGURED: no wallet database" },
        ],
      ]),
    );
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    expect(
      (await screen.findByText(/Wallet memory not configured/)).textContent,
    ).toMatch(/NOT_CONFIGURED/);
  });

  it("shows counts, UNKNOWN as not risk-free and explicitly no funding evidence", async () => {
    const fetch = respond(routes());
    vi.stubGlobal("fetch", fetch);
    const { container } = render(
      <WalletIntelligencePanel interval={5000} version={0} />,
    );
    const panel = await screen.findByRole("region", {
      name: "Wallet intelligence",
    });
    await within(panel).findByText(/UNKNOWN is not risk-free: it means/);
    expect(
      within(panel).getByLabelText("Missing evidence").textContent,
    ).toMatch(/NO_FUNDING_EVIDENCE/);
    const table = await within(panel).findByRole("table", { name: "Wallets" });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    const view = await screen.findByLabelText("Wallet detail");
    expect(view.textContent).toMatch(/Funding evidence: NONE/);
    await vi.waitFor(() =>
      expect(view.textContent).toMatch(/not evidence of no funding/),
    );
    expect(view.textContent).toMatch(/on-chain creator/);
    expect(view.textContent).toMatch(/Never assessed: UNKNOWN/);
    // Untrusted text stays text: no markup from the API is ever executed.
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    for (const [, init] of fetch.mock.calls)
      expect(init?.method ?? "GET").toBe("GET");
  });

  it("labels a synthetic fixture graph and pages through GET queries", async () => {
    const fetch = respond(routes([FIXTURE_EDGE]));
    vi.stubGlobal("fetch", fetch);
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const table = await screen.findByRole("table", { name: "Wallets" });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    expect(await screen.findByText("SYNTHETIC FIXTURE GRAPH")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await vi.waitFor(() =>
      expect(fetch.mock.calls.map((c) => String(c[0]))).toContain(
        "/api/solana/wallets?creators_only=true&limit=25&offset=25",
      ),
    );
  });

  it("never reads a timed-out graph as no relation", async () => {
    const timedOut: [string, unknown][] = routes().map(([prefix, body]) =>
      prefix.endsWith("/graph")
        ? [
            prefix,
            {
              root: WALLET,
              depth: 1,
              nodes: [],
              edges: [],
              truncated: true,
              truncation_reasons: ["TIMEOUT"],
            },
          ]
        : [prefix, body],
    );
    vi.stubGlobal("fetch", respond(timedOut));
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const table = await screen.findByRole("table", { name: "Wallets" });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    expect(await screen.findByText(/query timed out/)).toBeTruthy();
    expect(screen.queryByText(/No evidenced relation/)).toBeNull();
  });

  it("says so when the relation graph cannot be read", async () => {
    const ok = respond(routes());
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
        String(input).includes("/graph")
          ? new Response("{}", { status: 503 })
          : ok(input, init),
      ),
    );
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const table = await screen.findByRole("table", { name: "Wallets" });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    await screen.findByLabelText("Wallet detail");
    await vi.waitFor(() =>
      expect(screen.getByLabelText("Wallet detail").textContent).toMatch(
        /Relation graph/,
      ),
    );
    expect(screen.queryByText(/No evidenced relation/)).toBeNull();
  });

  it("has no trade, buy, sell, approve, sign or label control", async () => {
    vi.stubGlobal("fetch", respond(routes([FIXTURE_EDGE])));
    const { container } = render(
      <WalletIntelligencePanel interval={5000} version={0} />,
    );
    const table = await screen.findByRole("table", { name: "Wallets" });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    await screen.findByLabelText("Wallet detail");
    const labels = [...container.querySelectorAll("button, input, select")]
      .map((item) => item.textContent ?? item.getAttribute("type") ?? "")
      .join(" ");
    expect(labels).not.toMatch(
      /buy|sell|trade|approve|sign|assess|label|confirm|order/i,
    );
    expect(container.querySelector("form")).toBeNull();
  });

  it("shows analysis progress, coverage, cost and the queue without starting anything", async () => {
    const fetch = respond(routes());
    vi.stubGlobal("fetch", fetch);
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const view = await screen.findByLabelText("Wallet analysis");
    expect(view.textContent).toMatch(/not analysed 2/);
    expect(view.textContent).toMatch(/HISTORY_TRUNCATED 1/);
    expect(view.textContent).toMatch(/confirmed billing UNKNOWN/);
    expect(view.textContent).toMatch(/simulated requests, never sent/);
    expect(
      within(view).getByRole("table", { name: "Analysis cost model" })
        .textContent,
    ).toMatch(/4275/);
    const queue = await within(view).findByRole("table", {
      name: "Analysis queue",
    });
    expect(queue.textContent).toMatch(/NOT_ANALYSED, VERIFIED_CREATOR/);
    expect(
      within(view).getByRole("button", { name: "Queue: next page" }),
    ).toHaveProperty("disabled", true);
    for (const [, init] of fetch.mock.calls)
      expect(init?.method ?? "GET").toBe("GET");
  });

  it("counts a stopped request as an attempt, never as an analysis", async () => {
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
          // A version 1 summary as the API shows it (attempted re-labelled).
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
    const fetch = respond(
      routes().map(([path, body]) =>
        path === "solana/wallets/analysis" ? [path, stopped] : [path, body],
      ),
    );
    vi.stubGlobal("fetch", fetch);
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const view = await screen.findByLabelText("Wallet analysis");
    const text = view.textContent ?? "";
    expect(text).toMatch(/attempted 1/);
    expect(text).toMatch(/analysed \(complete history\) 0/);
    expect(text).toMatch(/stopped 1/);
    expect(text).toMatch(/pending \(no history read\) 3/);
    expect(text).not.toMatch(/analysed 1/);
    const runs = within(view).getByRole("list", { name: "Analysis runs" });
    expect(runs.textContent).toMatch(
      /PROVIDER_DATE_MISSING · planned 25 · attempted 1 · analysed 0 \(legacy summary\)/,
    );
    expect(runs.textContent).toMatch(
      /planned 25 · attempted 25 · analysed 24 · partially 1 · not reached 0 · FIXTURE/,
    );
    const running = within(runs)
      .getAllByRole("listitem")
      .find((item) => item.textContent?.includes("RUNNING"));
    expect(running?.textContent).not.toMatch(/planned|legacy/);
  });

  it("keeps partial histories apart from analysed ones (LIVE02 shape)", async () => {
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
          // LIVE02's stored version 2 summary as the API shows it recounted.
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
    const fetch = respond(
      routes().map(([path, body]) =>
        path === "solana/wallets/analysis" ? [path, live02] : [path, body],
      ),
    );
    vi.stubGlobal("fetch", fetch);
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const view = await screen.findByLabelText("Wallet analysis");
    const text = view.textContent ?? "";
    expect(text).toMatch(/analysed \(complete history\) 0/);
    expect(text).toMatch(/partially analysed 4/);
    expect(text).toMatch(/pending \(no history read\) 120/);
    expect(text).toMatch(/All analysed addresses/);
    expect(text).toMatch(/followed funders 1/);
    expect(text).not.toMatch(/analysed \(complete history\) [1-9]/);
    const runs = within(view).getByRole("list", { name: "Analysis runs" });
    expect(runs.textContent).toMatch(
      /PROVIDER_RATE_LIMITED · planned 25 · attempted 5 · analysed 0 · partially 5 · not reached 21 \(summary v2, recounted\)/,
    );
  });

  it("shows funding coverage, UNKNOWN reasons and flags without calling it fraud", async () => {
    const flagged: [string, unknown][] = routes().map(([prefix, body]) =>
      prefix.endsWith("/funding")
        ? [prefix, funding([FLAGGED_EDGE])]
        : [prefix, body],
    );
    vi.stubGlobal("fetch", respond(flagged));
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const table = await screen.findByRole("table", { name: "Wallets" });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    const history = await screen.findByLabelText("Funding history");
    expect(history.textContent).toMatch(/HISTORY_TRUNCATED/);
    expect(history.textContent).toMatch(/First funding: UNKNOWN/);
    expect(history.textContent).toMatch(/original funding NOT_VERIFIED/);
    expect(history.textContent).toMatch(/1 deposit\(s\) at a zero balance/);
    expect(history.textContent).not.toMatch(/PROVEN · original/);
    expect(
      within(history).getByLabelText("Unknown reasons").textContent,
    ).toMatch(/only a complete history can name it/);
    expect(history.textContent).toMatch(/flagged: LINKED_RISK/);
    expect(history.textContent).toMatch(/relation, not proof of fraud/);
    expect(history.textContent).toMatch(/SYNTHETIC FIXTURE DATA/);
  });

  it("says so when the funding history cannot be read", async () => {
    const ok = respond(routes());
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
        String(input).includes("/funding")
          ? new Response("{}", { status: 503 })
          : ok(input, init),
      ),
    );
    render(<WalletIntelligencePanel interval={5000} version={0} />);
    const table = await screen.findByRole("table", { name: "Wallets" });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    await screen.findByLabelText("Wallet detail");
    await vi.waitFor(() =>
      expect(screen.getByLabelText("Wallet detail").textContent).toMatch(
        /Funding history/,
      ),
    );
    expect(screen.queryByText(/First funding/)).toBeNull();
  });
});
