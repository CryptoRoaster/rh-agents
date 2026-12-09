import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { SolanaCockpit } from "@/components/solana/cockpit";

// Labelled UI fixture: synthetic values for component tests only.
const NOW = Date.parse("2026-12-06T12:00:00Z");
const ID = "0f6b1e2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b";

function dimension(name: string, band: string | null) {
  return {
    dimension: name,
    band,
    reason: band ? `${name} observed` : `${name} UNKNOWN: no evidence`,
    status: band ? "SCORED" : "UNKNOWN",
    points:
      band === "HIGH"
        ? 100
        : band === "MEDIUM"
          ? 50
          : band === "LOW"
            ? 0
            : null,
    inputs: {},
  };
}

function launch(overrides: Record<string, unknown> = {}) {
  return {
    id: ID,
    is_fixture: true,
    source: "PUMP_FUN",
    mint: "SyntheticMint1111111111111111111111111111111",
    curve_account: "SyntheticCurve111111111111111111111111111111",
    name: "Fixture A",
    symbol: "FXA",
    phase: "BONDING_CURVE",
    discovered_at: "2026-12-06T11:59:00Z",
    created_at: "2026-12-06T11:58:58Z",
    created_at_basis: "BLOCK_TIME",
    age_seconds: 62,
    age_basis: "BLOCK_TIME",
    detection_latency_ms: 1800,
    price: {
      quote_raw: "30000000000",
      base_raw: "1000000000000000",
      quote_mint: "So11111111111111111111111111111111111111112",
      quote_per_base_unit: "0.00003",
      sol_per_token: null,
    },
    liquidity: { quote_raw: "8000000000", sol: "8" },
    fdv: {
      quote_raw: "30000000000",
      sol: "30",
      basis: "price x total supply; no USD conversion",
    },
    score: {
      scored_at: "2026-12-06T11:59:30Z",
      total: 62,
      priority: "WATCH",
      coverage: "0.8",
      dimensions: [
        dimension("GAP", "HIGH"),
        dimension("LIQUIDITY", "MEDIUM"),
        dimension("SPEED", "HIGH"),
        dimension("WHALES", null),
        dimension("PULSE", "LOW"),
      ],
      freshness_seconds: 4,
      evidence_quality: "HIGH",
      quality_reasons: [],
      unknown_reasons: { WHALES: "WHALES UNKNOWN: no evidence" },
    },
    evidence_quality: "HIGH",
    finality: "FINALIZED",
    flags: [],
    missing_at_detection: [],
    unknown_fields: ["decimals"],
    safety: {
      status: "NOT_ASSESSED",
      trade_path: "NONE",
      notes: ["A high score is not a BUY approval."],
    },
    ...overrides,
  };
}

function status(mode: string, overrides: Record<string, unknown> = {}) {
  return {
    now: "2026-12-06T12:00:00Z",
    connection: {
      display_mode: mode,
      data_mode: mode === "DISCONNECTED" ? "LIVE_OBSERVE" : mode,
      connected: mode !== "DISCONNECTED",
      reason: mode === "DISCONNECTED" ? "HEARTBEAT_STALE" : null,
      heartbeat_age_seconds: 2,
    },
    run: {
      run_id: "r",
      mode: mode === "FIXTURE" ? "FIXTURE" : "LIVE_OBSERVE",
      is_fixture: mode === "FIXTURE",
      provider_host: "fixture://in-process",
      program_id: "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
      commitment: "confirmed",
      started_at: "2026-12-06T11:55:00Z",
      heartbeat_at: "2026-12-06T11:59:58Z",
      stopped_at: null,
      stop_reason: null,
      ws_state: "SUBSCRIBED",
      duration_seconds: 300,
    },
    budget: {
      rpc_requests: 12,
      max_rpc_requests: 300,
      http_attempts: 13,
      max_http_attempts: 400,
      retries: 1,
      rate_limited: 1,
      ws_messages: 120,
      max_ws_messages: 400000,
      ws_bytes: 240000,
      max_ws_bytes: 1500000000,
      reconnects: 1,
      max_reconnects: 10,
      rpc_by_method: { getTransaction: 4 },
      exhausted: null,
    },
    provider_errors: { HTTP_429: 1 },
    discovery: {
      launches_total: 2,
      per_minute: 1,
      per_hour: 2,
      latency_ms: {
        measured: 2,
        unknown: 0,
        median: 1800,
        p90: 2600,
        window: "1h",
      },
      phases: { BONDING_CURVE: 2 },
      sources: { PUMP_FUN: 2 },
      fixture_launches: 2,
    },
    outcomes: {},
    outcome_note:
      "Observed curve price change; not a realisable trading result.",
    safety: { status: "NOT_ASSESSED", trade_path: "NONE", notes: [] },
    ...overrides,
  };
}

const detail = {
  ...launch(),
  timeline: [
    {
      scored_at: "2026-12-06T11:59:10Z",
      total: 40,
      priority: "OBSERVE",
      coverage: "0.6",
      evidence_quality: "MEDIUM",
      bands: { GAP: "HIGH" },
    },
    {
      scored_at: "2026-12-06T11:59:30Z",
      total: 62,
      priority: "WATCH",
      coverage: "0.8",
      evidence_quality: "HIGH",
      bands: { GAP: "HIGH" },
    },
  ],
  outcomes: [
    {
      window_seconds: 300,
      due_at: "2026-12-06T12:04:00Z",
      status: "PENDING",
      measured_at: null,
      measurement: null,
    },
    {
      window_seconds: 900,
      due_at: "2026-12-06T12:14:00Z",
      status: "NO_ACTIVITY",
      measured_at: "2026-12-06T12:14:05Z",
      measurement: {
        reference_price: null,
        end_price: null,
        price_change: null,
        max_rise: null,
        max_drawdown: null,
        trades: 0,
        buys: 0,
        sells: 0,
        distinct_traders: 0,
        score_start: 62,
        score_end: 62,
        reasons: ["NO_TRADE_OBSERVED_IN_WINDOW"],
      },
    },
  ],
  outcome_note: "Observed curve price change; not a realisable trading result.",
  trades: { count: 0, recent: [] },
  evidence: { first_signature: "synthetic-signature" },
};

function respond(routes: Record<string, unknown>, failing: string[] = []) {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    const key = Object.keys(routes).find((prefix) => url.includes(prefix));
    if (failing.some((prefix) => url.includes(prefix)) || key === undefined)
      return new Response("{}", { status: 503 });
    return new Response(JSON.stringify(routes[key]), { status: 200 });
  });
}

function routes(mode = "FIXTURE") {
  return {
    "solana/status": status(mode),
    "solana/launches?": {
      now: "2026-12-06T12:00:00Z",
      total: 2,
      sort: "age",
      items: [
        launch(),
        launch({
          id: "1f6b1e2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b",
          symbol: "FXF",
          evidence_quality: "LOW",
          score: null,
        }),
      ],
    },
    [`solana/launches/${ID}`]: detail,
  };
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("solana discovery cockpit", () => {
  it("labels fixture data as FIXTURE, never as live", async () => {
    vi.stubGlobal("fetch", respond(routes("FIXTURE")));
    render(<SolanaCockpit />);
    const banner = await screen.findByRole("status", {
      name: "Data mode FIXTURE",
    });
    expect(banner.textContent).toMatch(/not live/);
    expect(screen.queryByText("LIVE OBSERVE")).toBeNull();
    const table = await screen.findByRole("table");
    expect(within(table).getAllByText("FIXTURE").length).toBe(2);
  });

  it("shows a stale live run as DISCONNECTED", async () => {
    vi.stubGlobal("fetch", respond(routes("DISCONNECTED")));
    render(<SolanaCockpit />);
    const banner = await screen.findByRole("status", {
      name: "Data mode DISCONNECTED",
    });
    expect(banner.textContent).toMatch(/HEARTBEAT_STALE/);
  });

  it("is DISCONNECTED with an explicit error when the API fails", async () => {
    vi.stubGlobal("fetch", respond(routes(), ["solana/status"]));
    render(<SolanaCockpit />);
    await screen.findByRole("status", { name: "Data mode DISCONNECTED" });
    expect((await screen.findAllByRole("alert"))[0].textContent).toMatch(
      /HTTP 503/,
    );
  });

  it("lists tokens with all five dimensions, UNKNOWNs and usage", async () => {
    vi.stubGlobal("fetch", respond(routes()));
    render(<SolanaCockpit />);
    const table = await screen.findByRole("table");
    const row = within(table).getByText("FXA").closest("tr")!;
    expect(row.textContent).toContain("8 SOL");
    expect(row.textContent).toContain("62");
    expect(within(row).getByTitle(/^WHALES: UNKNOWN/).textContent).toBe("W?");
    const unscored = within(table).getByText("FXF").closest("tr")!;
    expect(unscored.textContent).toContain("UNSCORED");
    expect(
      await screen.findByLabelText(/RPC requests: 12 \/ 300/),
    ).toBeTruthy();
    expect(screen.getByText("HTTP_429 × 1")).toBeTruthy();
    expect(screen.getByText("1.8 s")).toBeTruthy();
  });

  it("opens a launch with radar, history, outcomes and the safety note", async () => {
    vi.stubGlobal("fetch", respond(routes()));
    render(<SolanaCockpit />);
    fireEvent.click(
      await screen.findByRole("button", { name: "Open launch FXA" }),
    );
    const radar = await screen.findByRole("img", { name: /5D score radar/ });
    expect(radar.getAttribute("aria-label")).toContain("WHALES UNKNOWN");
    expect(screen.getByText(/NOT_ASSESSED/)).toBeTruthy();
    expect(screen.getByText(/per-token SOL price UNKNOWN/)).toBeTruthy();
    expect(screen.getByText("Score history (2)")).toBeTruthy();
    expect(screen.getByText("NO_ACTIVITY")).toBeTruthy();
    expect(
      screen.getAllByText(/not a realisable trading result/).length,
    ).toBeGreaterThan(0);
  });

  it("filters by phase and quality and sorts by score through GET queries", async () => {
    const fetch = respond(routes());
    vi.stubGlobal("fetch", fetch);
    render(<SolanaCockpit />);
    await screen.findByRole("table");
    fireEvent.change(screen.getByLabelText("Sort"), {
      target: { value: "score" },
    });
    fireEvent.change(screen.getByLabelText("Phase"), {
      target: { value: "MIGRATED" },
    });
    fireEvent.change(screen.getByLabelText("Data quality"), {
      target: { value: "LOW" },
    });
    await vi.waitFor(() =>
      expect(fetch.mock.calls.map((c) => String(c[0]))).toContain(
        "/api/solana/launches?sort=score&limit=200&phase=MIGRATED&quality=LOW",
      ),
    );
    for (const [, init] of fetch.mock.calls)
      expect(init?.method ?? "GET").toBe("GET");
  });

  it("refreshes every 5 s and stops when auto-refresh is off", async () => {
    const fetch = respond(routes());
    vi.stubGlobal("fetch", fetch);
    render(<SolanaCockpit />);
    await screen.findByRole("table");
    const before = fetch.mock.calls.length;
    await vi.advanceTimersByTimeAsync(5_000);
    expect(fetch.mock.calls.length).toBeGreaterThan(before);
    fireEvent.click(screen.getByRole("button", { name: /Auto-refresh on/ }));
    const paused = fetch.mock.calls.length;
    await vi.advanceTimersByTimeAsync(15_000);
    expect(fetch.mock.calls.length).toBe(paused);
  });

  it("has no trade, buy, sell, approve or sign control", async () => {
    vi.stubGlobal("fetch", respond(routes()));
    render(<SolanaCockpit />);
    await screen.findByRole("table");
    for (const button of screen.getAllByRole("button"))
      expect(button.textContent ?? "").not.toMatch(
        /\b(buy|sell|trade|approve|sign|execute)\b/i,
      );
  });
});
