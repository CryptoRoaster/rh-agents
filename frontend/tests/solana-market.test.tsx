import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MarketIntelligence } from "@/components/solana/ck/market/area";
import { gapsOf } from "@/components/solana/ck/market/charts";
import { domainOf, ticksOf, tipPlace } from "@/components/solana/ck/market/map";
import { AREAS } from "@/components/solana/ck/shell";
import {
  age,
  ageGroup,
  amount,
  chartRows,
  CHOICES,
  cleanQuery,
  compact,
  hoursOf,
  marketPath,
  price,
  queryOf,
  QUICK,
  SORTS,
  word,
  type MarketRow,
  type SeriesPoint,
} from "@/lib/market";
import { solanaTarget } from "@/lib/solana";

// Labelled UI fixture: SYNTHETIC values for component tests only.
const nav = vi.hoisted(() => ({
  query: "",
  push: vi.fn(),
  replace: vi.fn(),
  back: vi.fn(),
}));
const router = vi.hoisted(() => ({}) as Record<string, unknown>);
vi.mock("next/navigation", () => ({
  usePathname: () => "/solana/market-intelligence",
  useRouter: () => router,
  useSearchParams: () => new URLSearchParams(nav.query),
}));

const A = "SyntheticMarketA1111111111111111111111111111";
const B = "SyntheticMarketB1111111111111111111111111111";
const WALLET = "SyntheticWa11et11111111111111111111111111111";
const NOW = "2026-12-29T12:00:00+00:00";

const row = (mint: string, extra: Partial<MarketRow> = {}): MarketRow => ({
  mint,
  symbol: null,
  name: null,
  venue: "PUMP_AMM",
  pool: null,
  pools: 1,
  quote: "SOL",
  origin: "LAUNCH_FEED",
  in_sample: false,
  token_age_seconds: 864_000,
  token_age_basis: "LAUNCH_FEED_RECEIVED",
  pool_age_seconds: null,
  known_for_seconds: 864_000,
  last_observed_at: NOW,
  last_trade_at: NOW,
  evaluated_at: NOW,
  liquidity_usd: 250_000,
  liquidity_quote: 1_250,
  liquidity_at: NOW,
  liquidity_reason: null,
  price_quote: 0.0000005,
  price_usd: 0.0001,
  price_at: NOW,
  price_change_1h: 0.05,
  volume_1h: 100,
  volume_1h_usd: 20_000,
  volume_1h_complete: true,
  volume_24h: 900,
  volume_24h_usd: 180_000,
  volume_24h_complete: true,
  active_1h: 11,
  unknown_1h: 0,
  active_24h: 22,
  unknown_24h: 0,
  active_7d: 7,
  unknown_7d: 0,
  seen_end: NOW,
  seen_active: 11,
  seen_unknown: 0,
  seen_volume: 100,
  seen_change: 0.05,
  traders_1h: 60,
  traders_24h: 300,
  observed_wallets: 4,
  observed_independent: 3,
  check: "PASSED",
  security_at: NOW,
  risk_level: "NONE",
  score: 82,
  score_possible: 100,
  data_quality: "GOOD",
  evaluability: "PRICED",
  observation_need: "LOW",
  classes: { OLDER_LIQUID: true, STEADY: true },
  pattern: "SUSTAINED",
  stage: "WATCHLIST",
  stage_reason: null,
  spark: [1, 2, null, 3],
  ...extra,
});
const DARK = row(B, {
  venue: "CURVE",
  token_age_seconds: null,
  liquidity_usd: null,
  liquidity_quote: null,
  liquidity_reason: "NOT_READ",
  volume_1h: null,
  volume_1h_usd: null,
  volume_24h: 0,
  volume_24h_usd: null,
  volume_24h_complete: false,
  price_change_1h: null,
  seen_change: null,
  active_1h: 0,
  unknown_1h: 12,
  seen_active: 0,
  seen_unknown: 12,
  seen_volume: 0,
  active_24h: 0,
  unknown_24h: 24,
  observed_wallets: null,
  check: "OPEN",
  score: null,
  score_possible: null,
  spark: null,
});

const OVERVIEW = {
  available: true,
  now: NOW,
  rules: "mi-rules-1:fixture",
  summary: {
    compared: 2,
    registered: 9_000,
    class_OLDER_LIQUID: 1,
    open_OLDER_LIQUID: 1,
    class_STEADY: 1,
    liquidity_known: 1,
  },
  top: {
    items: [row(A)],
    tests: [{ key: "SECURITY", text: "Sicherheitsprüfung", markets: 1 }],
    complete: false,
  },
  capture: {
    state: "BUDGET_PAUSE",
    text: "Planmäßige Budgetpause der Marktbeobachtung",
    heartbeat_at: "2026-12-29T11:59:50+00:00",
    launch_feed: "CONNECTED",
    watching: [A],
    slots: 4,
    today: {
      credits_reserved: 700,
      connected_seconds: 7_200,
      outage_seconds: 60,
      day_seconds: 43_200,
      trades: 100,
    },
    budget: { available: 100, used_today: 900 },
    enrichment: "WAITING_FOR_BUDGET",
    enrichment_reason: "BUDGET:WORST_CASE_GUARD",
  },
  service: {
    state: "NOT_ACTIVATED",
    text: "Nicht freigegeben",
    last_run_at: "2026-12-29T11:00:00+00:00",
    stale: true,
    directory: "NOT_ACTIVATED",
  },
  sources: [],
  price_reference: { at: NOW, source: "fixture", current: true },
  wallet_notes: null,
};
const MAP = {
  available: true,
  unit: "usd",
  basis: "now",
  total: 2,
  with_position: 1,
  without_position: 1,
  shown: 1,
  target: { liquidity: 100_000, steps: 10 },
  points: [
    {
      mint: A,
      symbol: null,
      name: null,
      x: 250_000,
      y: 11,
      unknown: 0,
      size: 20_000,
      age_band: "7to30d",
      check: "PASSED",
      score: 82,
      at: NOW,
      liquidity_at: NOW,
    },
  ],
};
const point = (extra: Partial<SeriesPoint>): SeriesPoint => ({
  at: NOW,
  state: "ACTIVE",
  active_steps: 1,
  steps: 1,
  trades: 3,
  buys: 2,
  sells: 1,
  volume: 1,
  volume_complete: true,
  volume_usd: null,
  price: 2,
  price_usd: null,
  liquidity: 5,
  ...extra,
});
const DETAIL = {
  available: true,
  now: NOW,
  market: row(A),
  times: { token_created_at: NOW, first_seen_at: NOW, last_observed_at: NOW },
  creator: { address: WALLET, basis: "FEED_CLAIM", markets: 3 },
  origins: [{ key: "LAUNCH_FEED", text: "Launch-Meldung", at: NOW }],
  detail: {
    windows: {
      "1h": {
        trades: 10,
        buys: 6,
        sells: 4,
        buyers: 5,
        sellers: 3,
        wallets: 7,
      },
    },
    pauses: { median_gap_seconds: 4, longest_proven_seconds: 90 },
    risk: {
      level: "HINT",
      unknown: ["MINT_AUTHORITY"],
      items: [
        {
          key: "MINT_AUTHORITY",
          name: "Mint-Berechtigung",
          level: "UNKNOWN",
          value: null,
          evidence: "nicht gelesen",
          counter: "–",
        },
        {
          key: "TOP_WALLET_SHARE",
          name: "Volumenanteil des größten Wallets",
          level: "STRONG",
          value: 0.68,
          evidence: "7 Wallets",
          counter: "Bei wenig Handel dominiert schnell ein Wallet.",
        },
      ],
    },
    score: [
      {
        key: "liquidity",
        name: "Liquidität",
        max: 20,
        points: 14,
        status: "OK",
        inputs: {},
      },
      {
        key: "volume",
        name: "Volumenentwicklung",
        max: 15,
        points: 0,
        status: "MISSING",
        inputs: { reason: "HOUR_NOT_FULLY_OBSERVED" },
      },
    ],
    groups: [
      {
        hint_key: "g",
        kind: "SAME_SLOT_BUYS",
        size: 16,
        strength: 10,
        here: [WALLET],
      },
    ],
  },
  security: { status: "UNKNOWN", reason: "EXPIRED", known_at: NOW },
  pools: [],
  history: [
    {
      as_of: NOW,
      confirmed_at: NOW,
      score: 82,
      possible: 100,
      security: "UNKNOWN",
      risk: "HINT",
      rules: "r",
    },
  ],
  decisions: [],
  strategies: {
    protocol: "p",
    variants: [
      {
        variant: "A2",
        name: "Wallet-Nachahmung",
        signals: 5,
        checked: 2,
        priced: 1,
      },
    ],
  },
};
const WALLETS = {
  available: true,
  wallets: 1,
  trades: 3,
  shown: 1,
  groups: [],
  items: [
    {
      wallet: WALLET,
      is_creator: true,
      trades: 3,
      buys: 2,
      sells: 1,
      volume: 1.5,
      first_at: NOW,
      last_at: NOW,
      source: null,
      address_kind: "SIGNING_KEY",
      analysis_state: null,
      watch_state: "PRELIMINARY",
      observed: true,
      positions_closed: 2,
      automated: false,
      groups: ["g"],
      noted: [],
    },
  ],
};
const SERIES = {
  available: true,
  period: "24h",
  anchor: "now",
  step_seconds: 300,
  start: "2026-12-28T12:00:00+00:00",
  end: NOW,
  states: {},
  points: [point({}), point({ state: "UNOBSERVED", price: null })],
};

let asked: string[] = [];
let answers: Record<string, unknown> = {};
beforeEach(() => {
  asked = [];
  nav.query = "";
  nav.push.mockClear();
  nav.replace.mockClear();
  nav.back.mockClear();
  Object.assign(router, {
    push: nav.push,
    replace: nav.replace,
    back: nav.back,
  });
  window.localStorage.clear();
  answers = {
    "market-intelligence": OVERVIEW,
    "market-intelligence/markets": {
      available: true,
      now: NOW,
      total: 60,
      offset: 0,
      limit: 25,
      items: [row(A), DARK],
    },
    "market-intelligence/map": MAP,
    [`market-intelligence/market/${A}`]: DETAIL,
    [`market-intelligence/market/${A}/series`]: SERIES,
    [`market-intelligence/market/${A}/wallets`]: WALLETS,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      asked.push(url);
      const path = url.replace("/api/solana/", "").split("?")[0];
      const found = answers[path];
      if (typeof found === "number") return { ok: false, status: found };
      if (found === undefined) return { ok: false, status: 404 };
      return { ok: true, status: 200, json: async () => found };
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});
const params = (href: string) => new URLSearchParams(href.split("?")[1]);
const last = () => params(nav.push.mock.lastCall![0]);
const typed = () => params(nav.replace.mock.lastCall![0]);

describe("words and numbers", () => {
  it("never turns a missing value into a zero", () => {
    expect(amount(null, null)).toBeNull();
    expect(amount(null, 12.5)).toBe("12,5 SOL");
    expect(amount(875_000, 1)).toBe("$875 Tsd.");
    expect(age(null)).toBe("–");
    expect(compact(0)).toBe("0");
    expect(compact(0.00000001)).toBe("< 0,0001");
    expect(price(0.0000001234, "SOL")).toBe("0,0000001234 SOL");
    expect(ageGroup(null)).toBe("unknown");
    expect(ageGroup("gt90d")).toBe("older");
  });

  it("names every known code and marks an unknown one", () => {
    expect(word("READING_TOO_OLD")).toBe("letzte Ablesung zu alt");
    expect(word("BRAND_NEW")).toBe("Kennung brand new");
    expect(word(null)).toBe("unbekannt");
  });

  it("keeps the price through silence and ends the line at a gap", () => {
    const rows = chartRows(
      [
        point({}),
        point({ state: "SILENT", price: null, volume: null }),
        point({ state: "UNOBSERVED", price: null, volume: null }),
        point({ state: "SILENT", price: null, volume: null }),
      ],
      "price",
      false,
    );
    expect(rows.map((r) => r.value)).toEqual([2, 2, null, null]);
    const volume = chartRows(
      [
        point({ state: "SILENT", volume: null }),
        point({ state: "UNOBSERVED", volume: null }),
      ],
      "volume",
      false,
    );
    expect(volume.map((r) => r.value)).toEqual([0, null]);
    expect(volume[0].partial).toBe(false);
    const hour = point({ volume_complete: false });
    expect(chartRows([hour], "volume", false)[0].partial).toBe(true);
  });

  it("joins neighbouring unobserved steps and groups hours like the backend", () => {
    const step = 300_000;
    const at = (i: number) => new Date(i * step).toISOString();
    const points = Array.from({ length: 24 }, (_, i) =>
      point({
        at: at(i),
        state:
          i < 3
            ? "UNOBSERVED"
            : i < 12
              ? "SILENT"
              : i === 20
                ? "ACTIVE"
                : "UNOBSERVED",
      }),
    );
    expect(hoursOf(points)).toEqual(["PARTIAL", "ACTIVE"]);
    expect(gapsOf(chartRows(points, "price", false), step)).toHaveLength(3);
  });

  it("widens the map to its data instead of clipping it", () => {
    const far = [{ ...MAP.points[0], x: 9_000_000 }] as never;
    expect(domainOf(far, "usd")[1]).toBeGreaterThan(9_000_000);
    expect(ticksOf([5_000, 2_000_000], false)).toContain(100_000);
  });
});

describe("requests", () => {
  it("lets every filter, order and view through the read-only proxy", () => {
    const check = (path: string) => {
      const [name, query] = path.split("?");
      const target = solanaTarget(name.split("/"), new URLSearchParams(query));
      expect(target, path).not.toBeNull();
      expect([...target!.searchParams].sort()).toEqual(
        [...new URLSearchParams(query)].sort(),
      );
    };
    const base = queryOf(new URLSearchParams());
    for (const [key, { options }] of Object.entries(CHOICES))
      for (const [value] of options)
        check(marketPath("markets", { ...base, [key]: value }, [], {}));
    for (const [quick] of QUICK)
      check(
        marketPath("map", { ...base, quick }, [A, B], {
          unit: "sol",
          basis: "seen",
        }),
      );
    for (const sort of Object.keys(SORTS))
      check(
        marketPath("markets", base, [], {
          market_sort: sort,
          order: "asc",
          offset: "25",
          limit: "25",
        }),
      );
    check(`market-intelligence/market/${A}/series?period=30d&anchor=seen`);
    check(`market-intelligence/market/${A}/wallets`);
    for (const name of ["methodology", "segments", "efficiency"])
      check(`market-intelligence/${name}`);
  });

  it("refuses paths and values outside the list", () => {
    expect(
      solanaTarget(["market-intelligence", "enable"], new URLSearchParams()),
    ).toBeNull();
    expect(
      solanaTarget(
        ["market-intelligence", "market", "../x"],
        new URLSearchParams(),
      ),
    ).toBeNull();
    const target = solanaTarget(
      ["market-intelligence", "markets"],
      new URLSearchParams({ quick: "drop", q: "<script>", age: "lt15m" }),
    );
    expect(target!.search).toBe("?age=lt15m");
  });

  it("reads filters from the URL and ignores unknown ones", () => {
    const query = queryOf(
      new URLSearchParams("age=nope&check=PASSED&quick=x&q=a<b"),
    );
    expect(query).toMatchObject({
      age: "all",
      check: "PASSED",
      quick: "all",
      q: "ab",
    });
    expect(cleanQuery("  $WIF<> ")).toBe("$WIF");
  });

  it("searches all registered tokens, not only the compared ones", () => {
    const base = queryOf(new URLSearchParams("q=wif"));
    expect(marketPath("markets", base, [], {})).toContain("scope=all");
  });
});

describe("Market Intelligence", () => {
  it("is an area of the Solana navigation", () => {
    expect(AREAS.map((a) => a.href)).toContain("/solana/market-intelligence");
  });

  it("shows the cards, the state in words and an unfilled top list", async () => {
    render(<MarketIntelligence />);
    const cards = await screen.findByRole("group", { name: "Kennzahlen" });
    expect(cards.textContent).toContain("von 9.000 erfassten Token");
    expect(cards.textContent).toContain("1 noch offen");
    expect(
      screen.getAllByText(/Planmäßige Budgetpause/).length,
    ).toBeGreaterThan(0);
    expect(screen.getByText(/\(veraltet\)/)).toBeTruthy();
    expect(screen.getByLabelText("Bedingungen der Top 3")).toBeTruthy();
    fireEvent.click(
      within(cards).getByRole("button", { name: /Älter & liquide/ }),
    );
    expect(last().get("quick")).toBe("older_liquid");
  });

  it("shows unproven values as unproven and opens a row", async () => {
    render(<MarketIntelligence />);
    const table = await screen.findByRole("table", { name: /Token-Screener/ });
    const dark = table.querySelector(`tr[data-mint="${B}"]`)!;
    for (const key of [
      "age",
      "liquidity",
      "volume_1h",
      "volume_24h",
      "active_1h",
      "active_24h",
    ]) {
      const cell = dark.querySelector(`[data-col="${key}"]`)!;
      expect(cell.textContent!.startsWith("–"), key).toBe(true);
      expect(cell.textContent!.length, key).toBeGreaterThan(5); // the reason is said
    }
    fireEvent.click(dark);
    expect(nav.push.mock.lastCall![0]).toContain(`token=${B}`);
  });

  it("sorts, pages and filters through the URL", async () => {
    nav.query = "seite=2&age=ge24h";
    render(<MarketIntelligence />);
    const table = await screen.findByRole("table", { name: /Token-Screener/ });
    expect(
      asked.some((u) => u.includes("offset=25") && u.includes("age=ge24h")),
    ).toBe(true);
    fireEvent.click(within(table).getByRole("button", { name: "Alter" }));
    expect(last().get("sort")).toBe("age");
    expect(last().has("seite")).toBe(false);
    fireEvent.change(screen.getByLabelText("Prüfung"), {
      target: { value: "PASSED" },
    });
    expect(last().get("check")).toBe("PASSED");
    fireEvent.click(screen.getAllByRole("button", { name: /Zurücksetzen/ })[0]);
    // The order stays, every filter goes.
    expect(nav.push.mock.lastCall![0]).toBe(
      "/solana/market-intelligence?sort=age",
    );
  });

  it("waits for the typing to pause before it searches", async () => {
    render(<MarketIntelligence />);
    const field = await screen.findByRole("searchbox");
    fireEvent.change(field, { target: { value: "wi" } });
    fireEvent.change(field, { target: { value: "wif" } });
    expect(nav.replace).not.toHaveBeenCalled();
    await waitFor(() => expect(nav.replace).toHaveBeenCalledTimes(1));
    expect(typed().get("q")).toBe("wif");
  });

  it("keeps the watchlist in the browser and filters by it", async () => {
    const page = render(<MarketIntelligence />);
    const table = await screen.findByRole("table", { name: /Token-Screener/ });
    fireEvent.click(
      within(table).getAllByRole("button", { name: /merken/ })[0],
    );
    expect(nav.push).not.toHaveBeenCalled(); // the star does not open the row
    expect(screen.getByRole("button", { name: /Merkliste · 1/ })).toBeTruthy();
    page.unmount();
    nav.query = "quick=watch";
    render(<MarketIntelligence />);
    await waitFor(() =>
      expect(asked.some((u) => u.includes(`mints=${A}`))).toBe(true),
    );
  });

  it("walks the map by keyboard and opens a market", async () => {
    render(<MarketIntelligence />);
    const map = await screen.findByRole("application", { name: /Marktkarte/ });
    fireEvent.keyDown(map, { key: "ArrowRight" });
    expect(within(map).getByRole("status").textContent).toContain("11 von 12");
    fireEvent.keyDown(map, { key: "Enter" });
    expect(nav.push.mock.lastCall![0]).toContain(`token=${A}`);
    expect(
      screen.getByText(/1 ohne Beleg stehen nicht auf der Karte/),
    ).toBeTruthy();
  });

  it("starts the map in SOL while no dollar value is proven", async () => {
    answers["market-intelligence"] = {
      ...OVERVIEW,
      summary: { ...OVERVIEW.summary, liquidity_known: 0 },
      price_reference: { at: null, source: null, current: false },
    };
    render(<MarketIntelligence />);
    await waitFor(() =>
      expect(
        asked.some((u) => u.includes("/map?") && u.includes("unit=sol")),
      ).toBe(true),
    );
    expect(asked.some((u) => u.includes("unit=usd"))).toBe(false);
  });

  it("closes the filters in USD without a proven price and keeps those in SOL", async () => {
    answers["market-intelligence"] = {
      ...OVERVIEW,
      summary: { ...OVERVIEW.summary, liquidity_known: 0 },
      price_reference: { at: null, source: null, current: false },
    };
    render(<MarketIntelligence />);
    await screen.findByText(/^Filter in USD sind geschlossen/);
    const quick = screen.getByRole("group", { name: "Schnellfilter" });
    const off = (name: string) =>
      (within(quick).getByRole("button", { name }) as HTMLButtonElement)
        .disabled;
    expect(off("Älter & liquide")).toBe(true);
    expect(off("Etabliert")).toBe(true);
    expect(off("Stetiger Handel")).toBe(false);
    const options = within(
      screen.getByRole("combobox", { name: "Liquidität" }),
    ).getAllByRole("option") as HTMLOptionElement[];
    for (const option of options)
      expect(option.disabled, option.text).toBe(option.text.includes("$"));
  });

  it("shows the four tabs with evidence, warnings and links", async () => {
    nav.query = `token=${A}&reiter=sicherheit`;
    const page = render(<MarketIntelligence />);
    expect(
      await screen.findByText("Sicherheitsprüfung", { selector: "h2" }),
    ).toBeTruthy();
    expect(
      screen.getByText(/Sicherheit nicht belegt: Prüfung abgelaufen/),
    ).toBeTruthy();
    const risks = [...document.querySelectorAll(".mi-risks li b")].map(
      (x) => x.textContent,
    );
    expect(risks[0]).toContain("Volumenanteil"); // the conspicuous one leads
    page.unmount();

    nav.query = `token=${A}&reiter=prioritaet`;
    const second = render(<MarketIntelligence />);
    expect(await screen.findByText("Beobachtungspriorität")).toBeTruthy();
    expect(
      screen.getByText(/Keine Punkte: Stunde nicht vollständig beobachtet/),
    ).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: /Strategy Research öffnen/ })
        .getAttribute("href"),
    ).toBe(`/solana/strategy-research?panel=signals:A2&token=${A}`);
    second.unmount();

    nav.query = `token=${A}&reiter=wallets`;
    const third = render(<MarketIntelligence />);
    const table = await screen.findByRole("table", {
      name: "Handelnde Wallets",
    });
    const link = within(table).getByRole("link").getAttribute("href")!;
    expect(link).toContain(`/solana/wallets?wallet=${WALLET}`);
    expect(decodeURIComponent(link)).toContain(`token=${A}`);
    expect(screen.getByText(/16 Wallets/).textContent).toContain(
      "kaufen im selben Slot",
    );
    third.unmount();

    nav.query = `token=${A}`;
    render(<MarketIntelligence />);
    expect(await screen.findByText("6 Käufe")).toBeTruthy();
    expect(await screen.findByRole("img", { name: /24 Stunden/ })).toBeTruthy();
  });

  it("says when a token is not registered", async () => {
    nav.query = `token=${B}`;
    render(<MarketIntelligence />);
    expect(await screen.findByText("Token nicht erfasst.")).toBeTruthy();
  });

  it("names a missing schema and a failed read", async () => {
    answers["market-intelligence"] = {
      available: false,
      reason: "MARKET_SCHEMA_MISSING",
    };
    answers["market-intelligence/markets"] = 503;
    render(<MarketIntelligence />);
    expect(
      (await screen.findAllByText(/noch nicht eingerichtet/)).length,
    ).toBeGreaterThan(0);
    expect(
      await screen.findByText(/Token-Screener konnte nicht gelesen werden/),
    ).toBeTruthy();
  });

  it("keeps the last answer when a later read fails and says it is old", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<MarketIntelligence />);
    await screen.findByRole("table", { name: /Token-Screener/ });
    answers["market-intelligence/markets"] = 502;
    await act(() => vi.advanceTimersByTimeAsync(61_000));
    expect(
      screen.getByText(/Token-Screener: Aktualisierung fehlgeschlagen/),
    ).toBeTruthy();
    expect(screen.getByRole("table", { name: /Token-Screener/ })).toBeTruthy();
  });

  it("lets a delayed search undo nothing that was chosen meanwhile", async () => {
    const page = render(<MarketIntelligence />);
    const table = await screen.findByRole("table", { name: /Token-Screener/ });
    fireEvent.change(screen.getByRole("searchbox"), {
      target: { value: "vmy" },
    });
    fireEvent.click(table.querySelector(`tr[data-mint="${A}"]`)!);
    await waitFor(() => expect(nav.replace).toHaveBeenCalled());
    expect(typed().get("q")).toBe("vmy");
    expect(typed().get("token")).toBe(A);
    page.unmount();

    nav.replace.mockClear();
    render(<MarketIntelligence />);
    fireEvent.change(await screen.findByRole("searchbox"), {
      target: { value: "vmy" },
    });
    fireEvent.click(screen.getAllByRole("button", { name: /Zurücksetzen/ })[0]);
    await new Promise((done) => setTimeout(done, 400));
    expect(nav.replace).not.toHaveBeenCalled(); // the reset ended the typing
    expect((screen.getByRole("searchbox") as HTMLInputElement).value).toBe("");
  });

  it("closes a panel it opened by going back, a linked one by leaving it", async () => {
    nav.query = `token=${A}`;
    const page = render(<MarketIntelligence />);
    fireEvent.click(await screen.findByRole("button", { name: "Schließen" }));
    expect(nav.back).not.toHaveBeenCalled();
    expect(nav.replace.mock.lastCall![0]).toBe("/solana/market-intelligence");
    page.unmount();

    nav.query = "";
    const second = render(<MarketIntelligence />);
    const table = await screen.findByRole("table", { name: /Token-Screener/ });
    fireEvent.click(table.querySelector(`tr[data-mint="${A}"]`)!);
    nav.query = `token=${A}`;
    second.rerender(<MarketIntelligence />);
    fireEvent.click(await screen.findByRole("button", { name: "Schließen" }));
    expect(nav.back).toHaveBeenCalledTimes(1);
  });

  it("keeps the focus while the panel loads and gives it back", async () => {
    const page = render(<MarketIntelligence />);
    const open = (await screen.findAllByRole("button", { name: /öffnen$/ }))[0];
    open.focus();
    nav.query = `token=${A}`;
    page.rerender(<MarketIntelligence />);
    const close = screen.getByRole("button", { name: "Schließen" });
    expect(document.activeElement).toBe(close);
    await screen.findByText("6 Käufe"); // the content arrived
    expect(document.activeElement).toBe(close);
    nav.query = "";
    page.rerender(<MarketIntelligence />);
    expect(document.activeElement).toBe(open);
  });

  it("marks lower bounds and unobserved people in the panel", async () => {
    const part = row(A, {
      active_1h: 3,
      unknown_1h: 2,
      volume_1h: 0,
      volume_1h_usd: null,
      volume_1h_complete: false,
      traders_24h: 0,
      unknown_24h: 24,
      liquidity_usd: null,
      liquidity_reason: "READING_TOO_OLD",
      liquidity_at: "2026-12-21T05:40:00+00:00",
    });
    answers[`market-intelligence/market/${A}`] = { ...DETAIL, market: part };
    nav.query = `token=${A}`;
    render(<MarketIntelligence />);
    const facts = (
      await screen.findByText("Händler 24 h", { selector: ".mi-stats small" })
    ).closest(".mi-stats")!;
    expect(facts.textContent).toContain("≥ 3/12");
    expect(facts.textContent).not.toContain("0 SOL");
    expect(facts.textContent).toMatch(/Händler 24 h–/);
    expect(facts.textContent).toContain("21.12."); // the old reading carries its date
    expect(screen.getByText(/Fehlende Trades belegen keine Ruhe/)).toBeTruthy();
  });

  it("sorts liquidity by the unit it shows", async () => {
    answers["market-intelligence"] = {
      ...OVERVIEW,
      summary: { ...OVERVIEW.summary, liquidity_known: 0 },
    };
    render(<MarketIntelligence />);
    const table = await screen.findByRole("table", { name: /Token-Screener/ });
    fireEvent.click(within(table).getByRole("button", { name: "Liquidität" }));
    expect(last().get("sort")).toBe("liquidity_quote");
  });

  it("calls a lost heartbeat unexplained, not a planned pause", async () => {
    answers["market-intelligence"] = {
      ...OVERVIEW,
      capture: {
        ...OVERVIEW.capture,
        state: "NO_HEARTBEAT",
        text: "Kein Lebenszeichen der Datenerfassung",
        heartbeat_at: "2026-12-29T11:00:00+00:00",
      },
      service: {
        ...OVERVIEW.service,
        last_error: "TRANSIENT:OperationalError",
      },
    };
    render(<MarketIntelligence />);
    expect(
      await screen.findByText("Belegung der Plätze unbekannt"),
    ).toBeTruthy();
    const value = (label: string) =>
      screen.getByText(label).closest(".sr-metric")!.textContent;
    expect(value("Ungeklärt")).toContain("1 h");
    expect(value("Geplante Pausen und Wartezeit")).toContain("8 h 59 min");
    expect(value("Letzter Fehler")).toContain("vorübergehende Störung");
  });

  it("says when rows belong to the selection before", async () => {
    const page = render(<MarketIntelligence />);
    await screen.findByRole("table", { name: /Token-Screener/ });
    answers["market-intelligence/markets"] = 502;
    nav.query = "venue=PUMP_AMM";
    page.rerender(<MarketIntelligence />);
    expect(
      await screen.findByText(/Ergebnis der vorherigen Auswahl/),
    ).toBeTruthy();
  });

  it("does not call a page behind the end an empty result", async () => {
    nav.query = "seite=99";
    answers["market-intelligence/markets"] = {
      available: true,
      now: NOW,
      total: 60,
      offset: 2_450,
      limit: 25,
      items: [],
    };
    render(<MarketIntelligence />);
    expect(
      await screen.findByText("Diese Seite gibt es nicht mehr."),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Zur ersten Seite" }));
    expect(last().has("seite")).toBe(false);
  });

  it("keeps the map tooltip inside a narrow map", () => {
    for (const width of [260, 300, 480, 900])
      for (const cx of [0, 60, width / 2, width - 60, width]) {
        const { "data-side": side, style } = tipPlace(cx, 100, 8, width, 240);
        const start = { left: style.left - 248, right: style.left + 18 }[side];
        const edge = start ?? style.left;
        expect(edge).toBeGreaterThanOrEqual(0);
        expect(edge + 230).toBeLessThanOrEqual(width);
      }
  });

  it("has a German word for every watch state of a wallet", () => {
    const file = "../backend/src/solana/wallets/analytics/ranking.py";
    const list = /WATCH_STATES: Final = \(([^)]*)\)/.exec(
      readFileSync(file, "utf8"),
    )![1];
    const states = [...list.matchAll(/"([A-Z_]+)"/g)].map((m) => m[1]);
    expect(states.length).toBeGreaterThan(9);
    expect(states.filter((s) => word(s).startsWith("Kennung"))).toEqual([]);
  });
});
