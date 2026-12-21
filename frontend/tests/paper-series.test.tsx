import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { SeriesPanel } from "@/components/console/series-panel";
import { solanaTarget } from "@/lib/solana";
import {
  STATE_TEXT,
  type SeriesState,
  type SeriesView,
} from "@/lib/paper-series";
import type { Rule } from "@/lib/paper-trading";

vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(""),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function serve(body: unknown, status = 200) {
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    void init;
    const url = new URL(String(input), "http://cockpit.test");
    if (url.pathname !== "/api/solana/paper-series")
      return new Response("{}", { status: 404 });
    return new Response(JSON.stringify(body), { status });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function book(rule: Rule, changes: Record<string, unknown> = {}) {
  return {
    rule,
    windows_counted: 2,
    entries: 2,
    closed_trades: 1,
    wins: 1,
    losses: 0,
    unresolved_positions: 1,
    pnl_after_all_costs_lamports: 22_198_897,
    costs_lamports: 8_479_677,
    hit_rate: 1,
    max_drawdown_lamports: 0,
    best_trade_lamports: 22_198_897,
    worst_trade_lamports: 22_198_897,
    ...changes,
  };
}

function series(
  state: SeriesState,
  changes: Partial<SeriesView> = {},
): SeriesView {
  return {
    view: "paper-series-view-v1",
    available: true,
    reason: "NEXT_SLOT",
    series_id: "RH_SOLANA_STREAM_PAPER_SERIES_01",
    state,
    updated_at: "2026-12-21T12:00:00+00:00",
    next_window_at: "2026-12-21T13:00:00+00:00",
    series: {
      starts_at: "2026-12-21T04:00:00+00:00",
      ends_at: "2026-12-28T04:00:00+00:00",
      max_windows: 21,
      max_windows_per_day: 3,
      slots_utc: ["05:00", "13:00", "21:00"],
    },
    budget: {
      available: 679,
      needed: 321,
      enough: true,
      binding: "CONSUMER_DAY",
      reset_at: null,
    },
    current: null,
    windows: [
      {
        pilot: "stream-paper-pilot-04",
        window_id: "RH_SOLANA_STREAM_PAPER_SERIES_01_W001",
        phase: "COMPLETED",
        outcome: "COMPLETED",
        code: "RUN_COMPLETED",
      },
    ],
    cumulative: {
      books: [
        book("AGENTS"),
        book("FLOW_MOMENTUM", {
          closed_trades: 0,
          entries: 0,
          unresolved_positions: 0,
          pnl_after_all_costs_lamports: 0,
          hit_rate: null,
          max_drawdown_lamports: null,
        }),
        book("FIRST_SECURE_INSTANT", {
          closed_trades: 0,
          entries: 1,
          pnl_after_all_costs_lamports: 0,
          hit_rate: null,
          max_drawdown_lamports: null,
        }),
      ],
      totals: {
        windows_evidenced: 1,
        candidates_pool: 424,
        follows: 3,
        decision_instants: 46,
        reserved_credits: 291,
      },
      excluded: [],
    },
    trade_release: "NOT_GRANTED",
    ...changes,
  };
}

describe("continuous paper series panel", () => {
  it.each([
    "RUNNING",
    "WAITING_FOR_BUDGET",
    "WAITING_FOR_NEXT_WINDOW",
    "STOPPED",
    "ERROR",
  ] as SeriesState[])("shows the controller state %s", async (state) => {
    const fetch = serve(series(state));
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(screen.getByText(STATE_TEXT[state])).toBeTruthy(),
    );
    expect(
      container
        .querySelector("[data-series-state]")
        ?.getAttribute("data-series-state"),
    ).toBe(state);
    for (const [, init] of fetch.mock.calls) {
      expect(init?.method ?? "GET").toBe("GET");
      expect(init?.body ?? null).toBeNull();
    }
  });

  it("shows the next window, the remaining budget and the evidenced books", async () => {
    serve(series("WAITING_FOR_NEXT_WINDOW"));
    const { container } = render(<SeriesPanel />);
    await waitFor(() => expect(screen.getByText("679 Credits")).toBeTruthy());
    expect(screen.getByText(/05:00 · 13:00 · 21:00/)).toBeTruthy();
    expect(screen.getByText("1 / 21")).toBeTruthy();
    const agents = container.querySelector('[data-series-book="AGENTS"]');
    expect(agents?.textContent).toContain("+0,0222 SOL");
    const fsi = container.querySelector(
      '[data-series-book="FIRST_SECURE_INSTANT"]',
    );
    // An unresolved position is counted, never valued; no zero is made up.
    expect(fsi?.textContent).toContain("1 (ohne Wert)");
    const flow = container.querySelector('[data-series-book="FLOW_MOMENTUM"]');
    expect(flow?.textContent).toContain("nicht belegt");
    expect(screen.getByText(/trade_release NOT_GRANTED/)).toBeTruthy();
  });

  it("names the binding budget cap while waiting for budget", async () => {
    serve(
      series("WAITING_FOR_BUDGET", {
        reason: "CONSUMER_DAY",
        budget: {
          available: 37,
          needed: 321,
          enough: false,
          binding: "CONSUMER_DAY",
          reset_at: "2026-12-22T00:00:00+00:00",
        },
      }),
    );
    render(<SeriesPanel />);
    await waitFor(() => expect(screen.getByText("37 Credits")).toBeTruthy());
    expect(
      screen.getAllByText(/Tagesanteil MONITORING ausgeschöpft/).length,
    ).toBeGreaterThan(0);
    expect(screen.getByText(/frei ab/)).toBeTruthy();
  });

  it("keeps a running window apart as provisional", async () => {
    serve(
      series("RUNNING", {
        reason: "WINDOW_RUNNING",
        current: { pilot: "stream-paper-pilot-05", provisional: true },
      }),
    );
    render(<SeriesPanel />);
    await waitFor(() => expect(screen.getByText("läuft jetzt")).toBeTruthy());
    expect(screen.getByText(/nicht in den kumulierten Büchern/)).toBeTruthy();
  });

  it("says when no series exists and shows no figures", async () => {
    serve({
      view: "paper-series-view-v1",
      available: false,
      reason: "NO_SERIES",
      trade_release: "NOT_GRANTED",
    });
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(screen.getByText(/Kein Dauerbetrieb eingerichtet/)).toBeTruthy(),
    );
    expect(container.querySelector("[data-series-book]")).toBeNull();
  });

  it("shows an unreadable API as such, never as zero", async () => {
    serve({}, 502);
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(screen.getByText(/Dauerbetrieb nicht lesbar/)).toBeTruthy(),
    );
    expect(container.textContent).not.toContain("SOL");
  });

  it("proxies only the read-only series path", () => {
    const empty = new URLSearchParams();
    expect(solanaTarget(["paper-series"], empty)?.pathname).toBe(
      "/api/solana/paper-series",
    );
    expect(solanaTarget(["paper-series", "start"], empty)).toBeNull();
    expect(solanaTarget(["paper-series", "..", "status"], empty)).toBeNull();
  });
});

describe("event-driven paper operation", () => {
  const event = (state: SeriesState, changes: Partial<SeriesView> = {}) =>
    series(state, {
      operation: "EVENT",
      reason: "NO_CANDIDATE",
      next_window_at: null,
      series: {
        starts_at: "2026-12-20T21:00:00+00:00",
        ends_at: "2026-12-27T21:00:00+00:00",
        max_windows: 56,
        max_windows_per_day: 8,
        slots_utc: null,
      },
      open_positions: { positions: 1, by_rule: { AGENTS: 1 }, curves: ["m"] },
      credits: { spent_reserved: 642, ceiling: 6420 },
      discovery: {
        state: "DISCOVERY",
        reason: null,
        updated_at: "2026-12-21T12:00:00+00:00",
        connected_since: "2026-12-21T11:00:00+00:00",
        last_claim_at: "2026-12-21T11:59:58+00:00",
        usage: { messages: 1200, claims: 1180, reconnects: 0 },
        limits: { day_messages: 250000, day_reconnects: 200 },
        credits: 0,
      },
      trigger: null,
      ...changes,
    });

  it.each([
    "DISCOVERY",
    "SCANNING",
    "FOLLOWING",
    "PAPER_POSITION_OPEN",
    "WAITING_FOR_BUDGET",
    "RECOVERING",
  ] as SeriesState[])(
    "shows %s without a fixed trading time",
    async (state) => {
      serve(event(state));
      const { container } = render(<SeriesPanel />);
      await waitFor(() =>
        expect(screen.getByText(STATE_TEXT[state])).toBeTruthy(),
      );
      expect(container.textContent).not.toContain("Nächstes Fenster");
      expect(container.textContent).not.toContain("Slots UTC");
      expect(container.textContent).toContain("keine feste Uhrzeit");
      expect(container.querySelector("[data-series-event]")).toBeTruthy();
    },
  );

  it("shows the free discovery, open positions and the credit ceiling", async () => {
    serve(event("DISCOVERY"));
    const { container } = render(<SeriesPanel />);
    await waitFor(() => expect(screen.getByText("verbunden")).toBeTruthy());
    const facts = container.querySelector("[data-series-event]");
    expect(facts?.textContent).toContain("0 Credits");
    expect(facts?.textContent).toContain("1.180 neue Kurven");
    expect(facts?.textContent).toContain("642 / 6.420");
    expect(facts?.textContent).toContain("kein erfundener");
    expect(
      container.querySelector("[data-series-trigger]")?.textContent,
    ).toContain("offene Position");
  });

  it("names a running segment's trigger", async () => {
    serve(
      event("SCANNING", {
        open_positions: { positions: 0, by_rule: {}, curves: [] },
        trigger: { reason: "CANDIDATES", count: 3 },
      }),
    );
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(
        container.querySelector("[data-series-trigger]")?.textContent,
      ).toContain("läuft: 3 Kandidaten"),
    );
  });

  // RH-PAPER-OPERATION-RECOVERY-01
  it("shows a recovery in progress with its fault and next check", async () => {
    serve(
      event("RECOVERING", {
        reason: "TRANSIENT:LedgerUnavailable",
        recovery: {
          error: "LedgerUnavailable",
          detail: "not reachable",
          attempt: 2,
          max_attempts: 5,
          today: 3,
          day_limit: 24,
          retry_at: "2026-12-21T13:00:00+00:00",
        },
      }),
    );
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(container.querySelector("[data-series-recovery]")).toBeTruthy(),
    );
    const text = container.querySelector("[data-series-recovery]")?.textContent;
    expect(text).toContain("Versuch 2 / 5");
    expect(text).toContain("heute 3 / 24");
    expect(text).toContain("LedgerUnavailable: not reachable");
    expect(container.querySelector("[data-series-reason]")?.textContent).toBe(
      "vorübergehender Fehler: LedgerUnavailable",
    );
    expect(
      container.querySelector("[data-series-trigger]")?.textContent,
    ).toContain("kein Segment");
  });

  it("never shows a silent controller's discovery as connected", async () => {
    serve(
      event("ERROR", {
        reason: "CONTROLLER_NOT_REPORTING",
        discovery: {
          ...event("DISCOVERY").discovery!,
          live: false,
        },
        crash: { error: "ClockUnavailable", detail: "NO_VALID_ANSWER" },
      }),
    );
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(screen.getByText("Steuerung meldet sich nicht")).toBeTruthy(),
    );
    const facts = container.querySelector("[data-series-event]");
    expect(facts?.textContent).toContain("nicht live – zuletzt verbunden");
    expect(screen.queryByText("verbunden")).toBeNull();
    expect(
      container.querySelector("[data-series-fault]")?.textContent,
    ).toContain("Ursache: ClockUnavailable: NO_VALID_ANSWER");
  });

  it("names the fault an ERROR ended on", async () => {
    serve(
      event("ERROR", {
        reason: "RECOVERY_EXHAUSTED:TimeoutError",
        failure: { error: "TimeoutError", detail: "ledger" },
      }),
    );
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(
        screen.getByText("Wiederherstellung ausgeschöpft: TimeoutError"),
      ).toBeTruthy(),
    );
    expect(
      container.querySelector("[data-series-fault]")?.textContent,
    ).toContain("TimeoutError: ledger");
  });
});

describe("a succession of event-driven operations", () => {
  it("names the replaced operation whose windows it carries on", async () => {
    serve(
      series("DISCOVERY", {
        operation: "EVENT",
        series_id: "RH_SOLANA_STREAM_PAPER_SERIES_03",
        chain: [
          "RH_SOLANA_STREAM_PAPER_SERIES_02",
          "RH_SOLANA_STREAM_PAPER_SERIES_03",
        ],
        supersedes: "RH_SOLANA_STREAM_PAPER_SERIES_02",
        segments_per_day: 48,
        next_window_at: null,
      }),
    );
    const { container } = render(<SeriesPanel />);
    await waitFor(() =>
      expect(container.querySelector("[data-series-chain]")).toBeTruthy(),
    );
    expect(
      container.querySelector("[data-series-chain]")?.textContent,
    ).toContain("löst ab RH_SOLANA_STREAM_PAPER_SERIES_02");
  });
});
