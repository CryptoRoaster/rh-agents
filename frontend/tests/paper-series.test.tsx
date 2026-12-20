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
