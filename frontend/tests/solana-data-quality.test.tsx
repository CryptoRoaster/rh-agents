import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { SolanaCockpit } from "@/components/solana/cockpit";
import {
  creditLabel,
  launchesPath,
  outcomesPath,
  solanaTarget,
  untrustedText,
} from "@/lib/solana";

// Labelled UI fixture: synthetic values for component tests only.
const NOW = Date.parse("2026-12-07T12:00:00Z");
const ID = "0f6b1e2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b";
const BASE = "http://127.0.0.1:8100";
const NOTE = "Observed curve price change; not a realisable trading result.";

function quality(mode: string, price: string) {
  return {
    rules_version: "dq-v1",
    launch_mode: mode,
    mode_basis: "BONDING_CURVE_ACCOUNT_IS_MAYHEM_MODE",
    reserves: {
      real_quote_raw: "2000000000",
      real_token_raw: "700000000000000",
      virtual_quote_raw: "999000000000000",
      virtual_token_raw: "979900000000000",
      quote_mint: null,
      quote_basis: "IDL_DEFAULT_SOL",
      evidence_at: "2026-12-07T11:59:00Z",
      evidence_slot: 7,
      note: "Only real reserves are liquidity.",
    },
    price_quality: price,
    price_reasons: ["VIRTUAL_QUOTE_DIVERGES_FROM_REAL"],
    liquidity_quality: "REAL_RESERVES",
    liquidity_reasons: ["REAL_QUOTE_RESERVES"],
    executable_price: { status: "NOT_ASSESSED" },
  };
}

function launch(overrides: Record<string, unknown> = {}) {
  return {
    id: ID,
    is_fixture: true,
    source: "PUMP_FUN",
    mint: "SyntheticMint1111111111111111111111111111111",
    curve_account: "SyntheticCurve111111111111111111111111111111",
    name: '<img src=x onerror="alert(1)">',
    symbol: "<b>MAY</b>",
    phase: "BONDING_CURVE",
    discovered_at: "2026-12-07T11:59:00Z",
    created_at: null,
    created_at_basis: null,
    age_seconds: 60,
    age_basis: "RECEIVED_AT",
    detection_latency_ms: null,
    price: {
      quote_raw: "999000000000000",
      base_raw: "979900000000000",
      quote_mint: "So11111111111111111111111111111111111111112",
      quote_per_base_unit: "1.0194",
      sol_per_token: null,
      basis: "CURVE_COMPUTED",
      quality: "VIRTUAL_ADJUSTED",
      executable: "NOT_ASSESSED",
    },
    liquidity: {
      quote_raw: "2000000000",
      sol: "2",
      basis: "REAL_QUOTE_RESERVES (never virtual reserves)",
      quality: "REAL_RESERVES",
    },
    fdv: null,
    score: null,
    evidence_quality: "LOW",
    finality: "FINALIZED",
    flags: [],
    missing_at_detection: [],
    unknown_fields: [],
    safety: { status: "NOT_ASSESSED", trade_path: "NONE", notes: [] },
    launch_mode: "MAYHEM",
    price_quality: "VIRTUAL_ADJUSTED",
    liquidity_quality: "REAL_RESERVES",
    data_quality: quality("MAYHEM", "VIRTUAL_ADJUSTED"),
    ...overrides,
  };
}

function outcome(symbol: string, change: string, comparable: boolean) {
  return {
    launch_id: `${symbol}-id`,
    mint: null,
    symbol,
    rules_version: "dq-v1",
    window_seconds: 300,
    status: "MEASURED",
    launch_mode: comparable ? "STANDARD" : "MAYHEM",
    price_evidence: comparable ? "SUFFICIENT" : "INSUFFICIENT",
    comparable,
    exclusion_reasons: comparable ? [] : ["MODE_MAYHEM"],
    reference_price_quality: "VERIFIED",
    end_price_quality: comparable ? "VERIFIED" : "VIRTUAL_ADJUSTED",
    reference_real_quote_raw: "1",
    end_real_quote_raw: "2",
    price_change: change,
    note: NOTE,
  };
}

const distribution = {
  count: 0,
  min: null,
  p10: null,
  p25: null,
  median: null,
  p75: null,
  p90: null,
  max: null,
};

function status() {
  return {
    now: "2026-12-07T12:00:00Z",
    connection: {
      display_mode: "FIXTURE",
      data_mode: "FIXTURE",
      connected: false,
      reason: "DURATION_REACHED",
    },
    run: null,
    budget: {
      rpc_requests: null,
      max_rpc_requests: null,
      http_attempts: null,
      max_http_attempts: null,
      retries: null,
      rate_limited: null,
      ws_messages: null,
      max_ws_messages: null,
      ws_bytes: null,
      max_ws_bytes: null,
      reconnects: null,
      max_reconnects: null,
      rpc_by_method: {},
      exhausted: null,
    },
    provider_errors: {},
    discovery: {
      launches_total: 1,
      per_minute: 0,
      per_hour: 1,
      latency_ms: {
        measured: 0,
        unknown: 1,
        median: null,
        p90: null,
        window: "1h",
      },
      phases: {},
      sources: {},
      fixture_launches: 1,
    },
    outcomes: {},
    outcome_note: NOTE,
    safety: { status: "NOT_ASSESSED", trade_path: "NONE", notes: [] },
    schema_version: 3,
    providers: {
      available: true,
      discovery: {
        provider: "PUMPPORTAL_FREE",
        methods: [],
        stated_commitment: null,
        claims_total: 0,
        claims_last_hour: 0,
        by_kind: {},
        note: "",
      },
      enrichment: {
        provider: "HELIUS_FREE",
        reads_total: 0,
        by_kind_status: {},
      },
      budgets: [
        {
          provider: "HELIUS_FREE",
          period: "RUN",
          period_start: "RH_SOLANA_LIVE_OBSERVATION_02",
          credits_used: 377,
          credits_limit: 5000,
          requests: 359,
          requests_limit: null,
          http_attempts: 359,
          ws_messages: 0,
          ws_messages_limit: null,
          ws_bytes: 0,
          ws_bytes_limit: null,
          reconnects: 0,
          reconnects_limit: null,
          by_method: { getTransaction: 2 },
          exhausted: null,
          updated_at: null,
          credits: {
            expected: 359,
            expected_basis: "PROVIDER_CONFIRMED",
            reserved: 377,
            reserved_basis: "LEDGER_RESERVATION",
            billed: 359,
            billed_basis: "PROVIDER_CONFIRMED",
          },
        },
      ],
    },
    data_quality: {
      rules_version: "dq-v1",
      available: true,
      launches: {
        by_mode: { STANDARD: 231, MAYHEM: 208, UNKNOWN: 0 },
        price_quality: {
          VERIFIED: 200,
          VIRTUAL_ADJUSTED: 210,
          UNVERIFIED: 19,
          UNKNOWN: 10,
        },
        liquidity_quality: { REAL_RESERVES: 434, CURVE_CLOSED: 5, UNKNOWN: 0 },
      },
      outcomes: {
        "300": {
          windows: 412,
          by_status: { MEASURED: 409, CURVE_CLOSED: 3 },
          measured: 409,
          comparable: 200,
          excluded: 212,
          by_mode: {
            STANDARD: {
              measured: 210,
              sufficient_price_evidence: {
                ...distribution,
                count: 200,
                median: "0.1",
              },
              insufficient_price_evidence: { ...distribution, count: 10 },
            },
            MAYHEM: {
              measured: 199,
              sufficient_price_evidence: distribution,
              insufficient_price_evidence: {
                ...distribution,
                count: 199,
                median: "3",
              },
            },
            UNKNOWN: {
              measured: 0,
              sufficient_price_evidence: distribution,
              insufficient_price_evidence: distribution,
            },
          },
          exclusion_reasons: { MODE_MAYHEM: 199 },
        },
      },
      note: "Only real reserves are liquidity.",
    },
    rejected_events: {
      by_class: { curve_not_derived_from_mint: 16, foreign_pool: 8 },
      total: 24,
      pda_check: "UNCHANGED: a curve not derived from its mint is refused",
      samples: {
        available: false,
        reason: "SCHEMA_V2: no frames were sampled",
      },
      causes: "UNKNOWN: no sample of the refused frames was recorded",
    },
    provider_schema: {
      findings: {
        UNKNOWN_FIELD: { newField: 3 },
        FIELD_SET: { "create:ab": 1 },
      },
      deviations: 3,
      field_sets: 1,
      schema_deviation_observed: true,
    },
  };
}

function respond(routes: Record<string, unknown>) {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    const key = Object.keys(routes).find((prefix) => url.includes(prefix));
    if (key === undefined) return new Response("{}", { status: 503 });
    return new Response(JSON.stringify(routes[key]), { status: 200 });
  });
}

const ROUTES = {
  "solana/status": status(),
  "solana/launches?": { now: "", total: 1, sort: "age", items: [launch()] },
  "solana/outcomes?": {
    now: "",
    window_seconds: 300,
    ranking: [outcome("STD", "0.5", true)],
    ranking_basis: "STANDARD launches with sufficient price evidence only",
    raw_observations: [
      outcome("STD", "0.5", true),
      outcome("MAY", "40", false),
    ],
    raw_total: 2,
    statistics: null,
    note: NOTE,
  },
  [`solana/launches/${ID}`]: {
    ...launch(),
    timeline: [],
    outcomes: [],
    outcome_note: NOTE,
    trades: { count: 0, recent: [] },
    evidence: {},
  },
};

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("solana data quality", () => {
  it("allows the outcome ranking path and the quality filters, nothing else", () => {
    const url = solanaTarget(
      ["outcomes"],
      new URLSearchParams("window_seconds=300&mode=MAYHEM&evil=1"),
      BASE,
    );
    expect(url?.pathname).toBe("/api/solana/outcomes");
    expect(url?.searchParams.get("window_seconds")).toBe("300");
    expect(url?.searchParams.get("evil")).toBeNull();
    const launches = solanaTarget(
      ["launches"],
      new URLSearchParams("mode=FRAUD&price_quality=VERIFIED&window_seconds=7"),
      BASE,
    );
    expect(launches?.searchParams.get("mode")).toBeNull();
    expect(launches?.searchParams.get("price_quality")).toBe("VERIFIED");
    expect(launches?.searchParams.get("window_seconds")).toBeNull();
    expect(launchesPath("age", null, null, "MAYHEM", "VERIFIED")).toBe(
      "launches?sort=age&limit=200&mode=MAYHEM&price_quality=VERIFIED",
    );
    expect(outcomesPath(900)).toBe("outcomes?window_seconds=900&limit=50");
  });

  it("keeps expected, reserved and billed credits apart", () => {
    expect(creditLabel(undefined)).toMatch(/reserved only/);
    expect(
      creditLabel({
        expected: null,
        expected_basis: "UNKNOWN_COST:getSignaturesForAddress",
        reserved: 10,
        reserved_basis: "LEDGER_RESERVATION",
        billed: null,
        billed_basis: "NOT_CONFIRMED_BY_PROVIDER",
      }),
    ).toBe("expected UNKNOWN · reserved 10 · billed not confirmed by provider");
  });

  it("renders provider text as bounded plain text", () => {
    expect(untrustedText("a‮b\u0000c")).toBe("a?b?c");
    expect(untrustedText("x\u200fy\ufeffz")).toBe("x?y?z");
    expect(untrustedText("a\u2028b\u2060c\u061cd")).toBe("a?b?c?d");
    expect(untrustedText("x".repeat(100), 8)).toBe("xxxxxxxx…");
    expect(untrustedText(null)).toBe("UNKNOWN");
  });

  it("shows mode, real liquidity, price quality and never executes provider markup", async () => {
    vi.stubGlobal("fetch", respond(ROUTES));
    const { container } = render(<SolanaCockpit />);
    const tokens = await screen.findByRole("region", {
      name: "Discovered tokens",
    });
    const table = await within(tokens).findByRole("table");
    const row = (await within(table).findByText("<b>MAY</b>")).closest("tr")!;
    expect(row.textContent).toContain("MAYHEM");
    expect(row.textContent).toContain("VIRTUAL_ADJUSTED");
    expect(row.textContent).toContain("2 SOL"); // real reserves, not virtual
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Open launch <b>MAY</b>" }),
    );
    const reserves = await screen.findByLabelText("Curve reserves");
    expect(reserves.textContent).toMatch(/never exit liquidity/);
    expect(screen.getByText(/executable price not assessed/)).toBeTruthy();
  });

  it("separates the reliable ranking from raw observations and reports refusals", async () => {
    vi.stubGlobal("fetch", respond(ROUTES));
    render(<SolanaCockpit />);
    const ranking = await screen.findByLabelText("Reliable ranking");
    expect(ranking.textContent).toContain("STD");
    expect(ranking.textContent).not.toContain("MAY");
    const raw = screen.getByLabelText("Raw observations");
    expect(raw.textContent).toMatch(/MODE_MAYHEM/);
    const stats = screen.getByLabelText("Outcome statistics");
    expect(stats.textContent).toMatch(/200 comparable/);
    const refused = screen.getByLabelText("Refused provider events");
    expect(refused.textContent).toMatch(/curve_not_derived_from_mint 16/);
    expect(refused.textContent).toMatch(/UNKNOWN: no sample/);
    expect(screen.getByLabelText("Provider schema").textContent).toMatch(
      /newField 3/,
    );
    expect(screen.getByLabelText("HELIUS_FREE RUN credits").textContent).toBe(
      "expected 359 · reserved 377 · billed 359",
    );
  });

  it("filters by mode and price quality through GET queries", async () => {
    const fetch = respond(ROUTES);
    vi.stubGlobal("fetch", fetch);
    render(<SolanaCockpit />);
    await screen.findByLabelText("Mode");
    fireEvent.change(screen.getByLabelText("Mode"), {
      target: { value: "STANDARD" },
    });
    fireEvent.change(screen.getByLabelText("Price quality"), {
      target: { value: "VERIFIED" },
    });
    await vi.waitFor(() =>
      expect(fetch.mock.calls.map((c) => String(c[0]))).toContain(
        "/api/solana/launches?sort=age&limit=200&mode=STANDARD&price_quality=VERIFIED",
      ),
    );
    for (const [, init] of fetch.mock.calls)
      expect(init?.method ?? "GET").toBe("GET");
  });
});
