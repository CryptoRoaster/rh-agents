import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { WalletIntelligence } from "@/components/solana/ck/wallet-intelligence";
import { intelComparePath, intelRankingPath, solanaTarget } from "@/lib/solana";

const nav = vi.hoisted(() => ({ query: "" }));
vi.mock("next/navigation", () => ({
  usePathname: () => "/solana/wallets",
  useRouter: () => ({ replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

// Labelled UI fixture: synthetic addresses and values for component tests only.
const A = "SyntheticRankA11111111111111111111111111111";
const B = "SyntheticRankB11111111111111111111111111111";

const LEVELS = {
  PERFORMANCE: "STRONG",
  CONSISTENCY: "MODERATE",
  RISK: "LOW",
  REPRODUCIBILITY: "INSUFFICIENT_EVIDENCE",
  DATA_QUALITY: "STRONG",
  NETWORK_RISK: "UNKNOWN",
  ACTIVITY: "ACTIVE",
};

function row(address: string, rank: number) {
  return {
    rank,
    address,
    watch_state: "DEEP_ANALYSIS",
    watch_reason: "positive but below the minimums",
    profiles: ["SCALPING"],
    positions_closed: 40,
    positions_open: 2,
    closed_mints: 6,
    mints: 8,
    trades: 90,
    observed_days: 5.5,
    net_closed_sol: "3.655251212",
    net_realized_sol: "3.700000000",
    roi: 0.07,
    hit_rate: 0.6,
    profit_factor: 1.8,
    max_drawdown_sol: "0.645749100",
    hold_median_seconds: 39,
    entry_age_median_seconds: 75,
    net_without_top1_sol: "2.1",
    ci_low_sol: "0.657904098",
    ci_high_sol: "6.1",
    p_value: 0.0055,
    significant: false,
    repro_sol: { "15": null, "30": null, "60": null },
    levels: LEVELS,
    relation_kinds: [],
    qualified: false,
    last_trade_at: "2026-12-27T16:00:00+00:00",
    first_known_at: "2026-12-21T06:00:00+00:00",
    computed_at: "2026-12-27T17:00:00+00:00",
    stale: false,
    error: null,
  };
}

const OVERVIEW = {
  available: true,
  generated_at: "2026-12-27T17:30:00+00:00",
  rules: "wi-analytics-1:fixture",
  figures: {
    registered_wallets: 8360,
    traders: 3136,
    active_traders_24h: 903,
    new_traders_today: 516,
    analysed: 3136,
    evaluable: 647,
    fifo_sufficient: 12,
    lifecycle_sufficient: 2,
    preliminary: 29,
    qualified: 0,
    validated: 0,
    trades: 13620,
    stale: 0,
    failed: 0,
  },
  definitions: [
    {
      key: "evaluable",
      label: "Auswertbar (beobachtet)",
      rule: ">= 1 closed",
      source: "x",
      count: 647,
    },
    {
      key: "fifo_sufficient",
      label: "FIFO-belegt",
      rule: ">= 10 closed",
      source: "x",
      count: 12,
    },
    {
      key: "lifecycle_sufficient",
      label: "Analyse abgeschlossen und belegt",
      rule: "SUFFICIENT",
      source: "x",
      count: 2,
    },
    {
      key: "qualified",
      label: "Qualifiziert (Ranking)",
      rule: "all minimums",
      source: "x",
      count: 0,
    },
  ],
  watch_states: {
    INSUFFICIENT_DATA: 2304,
    NEW: 803,
    DEEP_ANALYSIS: 19,
    PRELIMINARY: 10,
  },
  levels: {},
  minimums: { closed_positions: 20, closed_mints: 8 },
  fdr_q: 0.1,
  views: {
    economic: "net > 0 also without the largest position",
    qualified: "every minimum",
  },
  last_run: {
    run_id: "r1",
    started_at: "2026-12-27T17:00:00+00:00",
    finished_at: "2026-12-27T17:00:09+00:00",
    state: "COMPLETED",
    trigger: "CLI",
    computed: 3136,
    failed: 0,
    remaining_stale: 0,
    seconds: 8.5,
  },
  operation: {
    enabled: true,
    activated_at: "2026-12-27T16:00:00+00:00",
    activated_by: "operator",
    last_check: {
      run_id: "r2",
      started_at: "2026-12-27T17:15:00+00:00",
      finished_at: "2026-12-27T17:15:00+00:00",
      state: "COMPLETED",
      trigger: "CONTROLLER",
      changed: 0,
      computed: 0,
      failed: 0,
      remaining_stale: 0,
      seconds: 0.2,
    },
    last_success: null,
    last_computation: {
      run_id: "r1",
      started_at: "2026-12-27T17:00:00+00:00",
      finished_at: "2026-12-27T17:00:09+00:00",
      state: "COMPLETED",
      trigger: "CLI",
      changed: 3136,
      computed: 3136,
      failed: 0,
      remaining_stale: 0,
      seconds: 8.5,
    },
    pending: 4,
    errors: 1,
    next_at: "2026-12-27T17:30:00+00:00",
    newest_import_at: "2026-12-27T16:59:00+00:00",
  },
  stale: false,
  stale_rule: "no analytics run in the last 3 h",
  series: {
    days: [],
    new_traders_by_day: { "2026-12-26": 600, "2026-12-27": 516 },
    trades_by_day: { "2026-12-26": 2500, "2026-12-27": 2100 },
  },
  scatter: [],
  aggregates: null,
  relations: null,
  cost_model: null,
  cost_model_at: null,
  discovery: { markets_by_state: { TRACKED: 460 }, newest_market_at: null },
  label: "OBSERVED",
};

const RANKING = {
  available: true,
  view: "economic",
  view_rule: "x",
  sort: "ci_low",
  order: "desc",
  total: 2,
  offset: 0,
  limit: 25,
  rows: [row(A, 1), row(B, 2)],
  ordering_rule: "sorted by ci_low",
  empty_reason: null,
};

const EMPTY_QUALIFIED = {
  ...RANKING,
  view: "qualified",
  total: 0,
  rows: [],
  empty_reason:
    "no wallet meets every minimum yet: the qualified list stays empty",
};

const WALLET = {
  available: true,
  summary: row(A, 1),
  detail: {
    metrics: {
      counts: { buys: 50, sells: 40 },
      realized: {},
      risk: { equity_curve_lamports: [1, 2, 3] },
    },
    replication: {
      delays: {
        "30": {
          status: "REPRODUCIBILITY_UNKNOWN",
          priced_positions: 2,
          closed_curve_positions: 40,
          unpriced_reasons: { ENTRY_NO_PROVEN_SUCCESSOR: 38 },
          by_size: {},
        },
      },
    },
    dimensions: {
      PERFORMANCE: {
        level: "STRONG",
        value: null,
        basis: "ci low > 0",
        inputs: {},
        coverage: null,
        uncertainty: null,
        missing: [],
      },
    },
  },
  missing_information: ["OPEN_POSITIONS_NOT_VALUED"],
  history: [],
  relations: [],
  snapshots: [],
  label: "x",
};

type Routes = [string, unknown][];

function respond(table: Routes) {
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  return vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    const hit = table.find(([prefix]) => url.includes(prefix));
    if (hit === undefined) return new Response("{}", { status: 404 });
    return new Response(JSON.stringify(hit[1]), { status: 200 });
  });
}

function routes(): Routes {
  return [
    ["intelligence/ranking?view=qualified", EMPTY_QUALIFIED],
    ["intelligence/ranking", RANKING],
    [`intelligence/wallet/${A}`, WALLET],
    [
      "intelligence/compare",
      { available: true, rows: [row(A, 1), row(B, 2)], missing: [] },
    ],
    [
      "intelligence/relations",
      { available: true, nodes: [], edges: [], hints: [], label: "x" },
    ],
    [
      "intelligence/validation",
      {
        available: true,
        generated_at: "x",
        snapshots: [],
        validated: [],
        validated_rule: "x",
        rules: {
          horizons_hours: [24, 168, 720],
          market_sources: [],
          independence: "x",
          exploratory_note: "y",
        },
      },
    ],
    ["solana/wallets/intelligence", OVERVIEW],
  ];
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Wallet-Intelligence-Analyse (Cockpit)", () => {
  it("opens the wallet a link on the same page asks for", async () => {
    const one = "SyntheticWa11etAsked111111111111111111111";
    const fetch = respond(routes());
    vi.stubGlobal("fetch", fetch);
    nav.query = "gruppe=1";
    const view = render(<WalletIntelligence />);
    await screen.findByText("Registrierte Wallets");
    nav.query = `wallet=${one}`;
    view.rerender(<WalletIntelligence />);
    await vi.waitFor(() =>
      expect(
        fetch.mock.calls.some(([input]) => String(input).includes(one)),
      ).toBe(true),
    );
    nav.query = "";
  });

  it("zeigt Überblick, vier getrennte Auswertbarkeits-Begriffe und liest nur", async () => {
    const fetch = respond(routes());
    vi.stubGlobal("fetch", fetch);
    render(<WalletIntelligence />);
    await screen.findByText("Registrierte Wallets");
    expect(
      screen.getByText("FIFO-belegt", { selector: ".ck-figure-label" }),
    ).toBeTruthy();
    const terms = screen.getByRole("table", {
      name: "Begriffe und ihre Anzahl",
    });
    expect(within(terms).getAllByRole("row")).toHaveLength(5);
    for (const [input, init] of fetch.mock.calls) {
      expect(init?.method ?? "GET").toBe("GET");
      // Its own analysis, and the group from the joint read-only answer.
      expect(String(input)).toMatch(
        /^\/api\/solana\/(wallets\/intelligence|intelligence\/groups$)/,
      );
    }
    // activation, last check and last real computation are three things
    const text = document.body.textContent ?? "";
    expect(text).toMatch(/Aktivierungaktiv seit 27\.12\.2026/);
    expect(text).toMatch(/Letzte Prüfung27\.12\.2026.*?0 berechnet/);
    expect(text).toMatch(/Letzte Berechnung27\.12\.2026.*?3\.136 berechnet/);
  });

  it("leere qualifizierte Liste bleibt leer und nennt den Grund", async () => {
    vi.stubGlobal("fetch", respond(routes()));
    render(<WalletIntelligence />);
    const view = await screen.findByRole("combobox", { name: "Ansicht" });
    fireEvent.change(view, { target: { value: "qualified" } });
    expect(await screen.findByText(/qualified list stays empty/)).toBeTruthy();
  });

  it("öffnet das Detail, trennt Hypothese von Beobachtung und zeigt unbekannte Reproduzierbarkeit", async () => {
    vi.stubGlobal("fetch", respond(routes()));
    render(<WalletIntelligence />);
    const table = await screen.findByRole("table", {
      name: "Rangliste der Wallets",
    });
    fireEvent.click(within(table).getAllByRole("button")[0]);
    const detail = await screen.findByRole("region", { name: "Wallet-Detail" });
    expect(
      await within(detail).findByText(
        "Hypothetischer Nachfolger (nicht beobachtet)",
      ),
    ).toBeTruthy();
    expect(
      within(detail).getByText(/ENTRY_NO_PROVEN_SUCCESSOR 38/),
    ).toBeTruthy();
    expect(
      within(detail).getByRole("button", { name: `Adresse ${A} kopieren` }),
    ).toBeTruthy();
  });

  it("vergleicht zwei markierte Wallets", async () => {
    vi.stubGlobal("fetch", respond(routes()));
    render(<WalletIntelligence />);
    const table = await screen.findByRole("table", {
      name: "Rangliste der Wallets",
    });
    for (const box of within(table).getAllByRole("checkbox"))
      fireEvent.click(box);
    expect(
      await screen.findByRole("region", { name: "Vergleich" }),
    ).toBeTruthy();
  });

  it("zeigt die fehlende Analyse als Zustand, nicht als Null", async () => {
    vi.stubGlobal(
      "fetch",
      respond([
        [
          "solana/wallets/intelligence",
          { available: false, reason: "WALLET_SCHEMA_BELOW_10" },
        ],
      ]),
    );
    render(<WalletIntelligence />);
    expect(
      await screen.findByText(/Analyse noch nicht verfügbar/),
    ).toBeTruthy();
  });
});

describe("Proxy-Grenze der Analyse", () => {
  it("lässt nur die Analyse-Pfade und gültige Parameter durch", () => {
    const ok = solanaTarget(
      ["wallets", "intelligence", "ranking"],
      new URLSearchParams(
        "view=economic&rank_sort=ci_low&order=desc&state=QUALIFIED&profile=SCALPING&min_closed=5&offset=25&limit=25&q=Abc",
      ),
    );
    expect(ok?.searchParams.get("view")).toBe("economic");
    expect(ok?.searchParams.get("min_closed")).toBe("5");
    const bad = solanaTarget(
      ["wallets", "intelligence", "ranking"],
      new URLSearchParams("view=drop&rank_sort=1;x&state=evil&profile=<x>"),
    );
    expect(bad?.searchParams.get("view")).toBeNull();
    expect(bad?.searchParams.get("rank_sort")).toBeNull();
    expect(bad?.searchParams.get("state")).toBeNull();
    expect(
      solanaTarget(["wallets", "intelligence", "run"], new URLSearchParams()),
    ).toBeNull();
    expect(
      solanaTarget(
        ["wallets", "intelligence", "wallet", A],
        new URLSearchParams(),
      ),
    ).not.toBeNull();
    expect(
      solanaTarget(
        ["wallets", "intelligence", "wallet", "x/../y"],
        new URLSearchParams(),
      ),
    ).toBeNull();
  });

  it("baut Ranglisten- und Vergleichspfade", () => {
    expect(
      intelRankingPath({ view: "all", sort: "roi", order: "asc", offset: 0 }),
    ).toBe(
      "wallets/intelligence/ranking?view=all&rank_sort=roi&order=asc&offset=0&limit=25",
    );
    expect(intelComparePath([A, B])).toBe(
      `wallets/intelligence/compare?addresses=${A},${B}`,
    );
    const compare = solanaTarget(
      ["wallets", "intelligence", "compare"],
      new URLSearchParams(`addresses=${A},${B}`),
    );
    expect(compare?.searchParams.get("addresses")).toBe(`${A},${B}`);
  });
});
