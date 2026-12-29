import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { chartRows, gapsOf } from "@/components/solana/ck/strategy/charts";
import { StrategyResearch } from "@/components/solana/ck/strategy/area";
import { shade } from "@/components/solana/ck/strategy/sensitivity";
import { solanaTarget } from "@/lib/solana";
import {
  DEFAULTS,
  FILTERS,
  FILTER_TEXT,
  filtersOf,
  panelOf,
  researchPath,
  signed,
  sol,
  type StrategyId,
} from "@/lib/strategy";

// Labelled UI fixture: synthetic values for component tests only.
const nav = vi.hoisted(() => ({
  query: "",
  push: vi.fn(),
  replace: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  usePathname: () => "/solana/strategy-research",
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

const WALLET = "SyntheticRankA11111111111111111111111111111";
const MINT = "SyntheticMint1111111111111111111111111111111";
const KEY = "ab".repeat(32);
const REASONS = {
  COUNTED: "Gewertet",
  SECURITY_UNKNOWN: "Sicherheit nicht belegt",
  EXIT_UNKNOWN: "Kurs beim Ausstieg fehlt",
};

function item(id: StrategyId, net: number | null, extra = {}) {
  const counted = net === null ? 0 : 2;
  return {
    id,
    name: id,
    short: id,
    variant: { A: "A2", B: "B3_60", C: "C", M: "M" }[id as "A"] ?? "RANDOM",
    variant_name: "Variante",
    rule: "Regeltext",
    exit: "T60",
    signals: 10,
    signal_tokens: 5,
    security_checked: 4,
    security_passed: 4,
    permitted: 4,
    entries_proven: 3,
    coverage: counted / 10,
    funnel: { COUNTED: counted, SECURITY_UNKNOWN: 6, EXIT_UNKNOWN: 1 },
    still_open: 0,
    exit_missing_share: 0.33,
    worst_case_net: -150_000_000,
    sample_warning: null,
    research_status: "EXPLORATORY",
    validation_verdict: "INSUFFICIENT_EVIDENCE",
    figures:
      net === null
        ? { positions: 0, status: "NO_EVALUATED_POSITION" }
        : {
            positions: counted,
            status: "EVALUATED",
            tokens: 2,
            days: 1,
            net,
            gross: net + 10_000_000,
            trading: 4_000_000,
            impact: 1_000_000,
            slippage: 4_000_000,
            network: 100_000,
            priority: 900_000,
            mean: net / 2,
            median: net / 2,
            hit_rate: 0.5,
            roi: net / 2e8,
            profit_factor: null,
            max_drawdown: 5_000_000,
            interval: { status: "NOT_COMPUTABLE", reason: "TOO_FEW_TOKENS" },
          },
    curve:
      net === null
        ? []
        : [
            {
              at: "2026-12-21T08:00:00+00:00",
              net: net / 2,
              drawdown: 0,
              return: 0.01,
              n: 1,
            },
            {
              at: "2026-12-21T10:00:00+00:00",
              net,
              drawdown: 0,
              return: 0.02,
              n: 2,
            },
          ],
    ...extra,
  };
}

const RUN = {
  started_at: "2026-12-28T06:00:00+00:00",
  finished_at: "2026-12-28T06:00:07+00:00",
  state: "COMPLETED",
  markets: 5,
  failed: 0,
  remaining: 0,
  seconds: 7,
};
const PROTOCOL = {
  protocol: "wi-research-1:fixture",
  frozen_at: "2026-12-28T06:00:00+00:00",
  cutoff_at: "2026-12-28T06:00:00+00:00",
};
const OVERVIEW = {
  available: true,
  generated_at: "2026-12-28T06:10:00+00:00",
  protocol: PROTOCOL,
  operation: {
    activation: { enabled: true, since: "2026-12-28T06:00:00+00:00" },
    last_check: RUN,
    last_work: RUN,
    stale: false,
    markets: 5,
    markets_pending: 0,
    markets_failed: 0,
    signals: 40,
    newest_trade_at: "2026-12-28T05:00:00+00:00",
  },
  window: {
    requested_from: "2026-11-28T06:10:00+00:00",
    observed_from: "2026-12-21T05:00:00+00:00",
    days_requested: 31,
    days_observed: 4,
    complete: false,
    days: [{ day: "2026-12-21", trades: 9, markets: 2 }],
  },
  strategies: [
    item("A", 20_000_000),
    item("B", -30_000_000),
    item("C", null),
    item("M", -10_000_000),
  ],
  common_cases: 1,
  common_by_pair: {},
  reasons: REASONS,
};
const ROW = {
  key: KEY,
  variant: "A2",
  reason: "SECURITY_UNKNOWN",
  reason_detail: null,
  status: "excluded",
  mint: MINT,
  signal_at: "2026-12-21T08:00:00+00:00",
  known_at: "2026-12-21T08:00:01+00:00",
  detection_seconds: 1,
  phase: "DEV",
  entry_at: null,
  exit_at: null,
  net: null,
  costs: null,
  lead_wallet: WALLET,
  wallets: [{ address: WALLET, at: "2026-12-21T08:00:00+00:00" }],
  cohort: "SUCCESS",
  pattern: null,
  security: "UNKNOWN",
  security_detail: { reason: "NO_EVIDENCE" },
  market_kind: "STANDARD",
  market_phase: "EARLY_CURVE",
  liquidity: 2_000_000_000,
  token_age: 60,
  known_then: true,
  features: { return_60: 0.05 },
  consensus: null,
  after: null,
};
const CELL = {
  positions: 2,
  tokens: 2,
  net: -4_000_000,
  mean: -2_000_000,
  hit_rate: 0.5,
  signals: 10,
  coverage: 0.2,
  exit_unknown: 1,
};
const ANSWERS: Record<string, unknown> = {
  "": OVERVIEW,
  signals: {
    available: true,
    variant: "A2",
    strategy: "A",
    total: 1,
    counts: {},
    offset: 0,
    limit: 25,
    reasons: REASONS,
    rows: [ROW],
  },
  sensitivity: {
    available: true,
    delays: [5, 30],
    sizes: [100_000_000],
    strategies: [
      {
        id: "A",
        name: "A",
        variant: "A2",
        cells: [5, 30].map((delay) => ({
          ...CELL,
          delay,
          size: 100_000_000,
          same: { ...CELL, positions: 1, net: -1_000_000 },
        })),
      },
    ],
  },
  "strategy/A": {
    ...item("A", 20_000_000),
    available: true,
    reasons: REASONS,
    variants: [],
    tested_variants: 1,
    exits: [],
    delays: [],
    path: { positions: 0 },
    groups: {},
    tokens: [],
    wallets: [],
  },
};

let asked: string[] = [];
beforeEach(() => {
  asked = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      asked.push(input);
      const path = input
        .replace("/api/solana/strategy-research", "")
        .replace(/^\//, "")
        .split("?")[0];
      const body = ANSWERS[path] ?? {
        available: false,
        reason: "nicht in der Testkulisse",
      };
      return new Response(JSON.stringify(body), { status: 200 });
    }),
  );
});
afterEach(() => {
  cleanup();
  nav.query = "";
  nav.push.mockReset();
  nav.replace.mockReset();
  vi.unstubAllGlobals();
});

describe("Formate und URL-Zustand", () => {
  it("zeigt Unbekanntes nie als null und rundet nicht auf ein falsches Vorzeichen", () => {
    expect(sol(null)).toBe("–");
    expect(signed(undefined)).toBe("–");
    expect(signed(0)).toBe("0,000");
    expect(signed(-1_000)).toBe("0,000");
    expect(signed(-20_000_000)).toBe("−0,020");
  });

  it("liest Filter aus der Adresse und verwirft Unbekanntes", () => {
    const found = filtersOf(
      new URLSearchParams("delay=5&cost=free&period=7d&x=1"),
    );
    expect(found).toEqual({ ...DEFAULTS, delay: "5", period: "7d" });
  });

  it("schickt jeden angebotenen Filterwert unverändert bis zum Backend", () => {
    for (const [key, values] of Object.entries(FILTERS)) {
      for (const value of values) {
        expect(
          FILTER_TEXT[key as keyof typeof FILTER_TEXT][value],
        ).toBeTruthy();
        const [path, query] = researchPath("", {
          ...DEFAULTS,
          [key]: value,
        }).split("?");
        const target = solanaTarget(
          path.split("/"),
          new URLSearchParams(query),
          "http://127.0.0.1:1",
        );
        expect(String(target), `${key}=${value}`).toContain(`${key}=${value}`);
      }
    }
  });

  it("öffnet nur bekannte Ansichten", () => {
    expect(panelOf("detail:B")).toEqual({ kind: "detail", id: "B" });
    expect(panelOf(`signal:${KEY}`)).toEqual({ kind: "signal", key: KEY });
    for (const wrong of ["detail:X", "signal:12", "wallet:../x", "boom", ""])
      expect(panelOf(wrong)).toBeNull();
  });
});

describe("Kurve", () => {
  const curve = (values: [string, number][]) =>
    values.map(([at, net]) => ({ at, net, drawdown: 0, return: 0, n: 1 }));

  it("hält je Reihe den letzten Wert und erfindet keine Punkte", () => {
    const rows = chartRows(
      [
        { id: "A", curve: curve([["2026-12-21T08:00:00Z", 5]]) },
        { id: "B", curve: curve([["2026-12-21T09:00:00Z", -3]]) },
        { id: "C", curve: [] },
      ],
      "net",
    );
    expect(rows.map((r) => [r.A, r.B, r.C])).toEqual([
      [0, 0, undefined],
      [5, 0, undefined],
      [5, -3, undefined],
    ]);
  });

  it("kennzeichnet Tage ohne Aufzeichnung", () => {
    const rows = [
      { at: Date.parse("2026-12-21T08:00:00Z") },
      { at: Date.parse("2026-12-26T08:00:00Z") },
    ];
    expect(
      gapsOf(rows, [{ day: "2026-12-21" }, { day: "2026-12-26" }]),
    ).toEqual([
      {
        from: Date.parse("2026-12-22T00:00:00Z"),
        to: Date.parse("2026-12-26T00:00:00Z"),
      },
    ]);
  });
});

describe("Strategy Research", () => {
  it("zeigt drei Karten mit denselben Zahlen wie die Matrix und fehlende Werte als fehlend", async () => {
    render(<StrategyResearch />);
    const cards = await screen.findByLabelText("Strategien");
    const [first, , third] = within(cards).getAllByRole("button");
    expect(first.textContent).toContain("Wallet-Nachahmung");
    expect(first.textContent).toContain("+0,020");
    expect(first.textContent).toContain("Explorativ");
    expect(third.textContent).toContain("Marktmuster");
    expect(third.textContent).not.toMatch(/0,000/);
    const table = screen.getAllByRole("table")[0];
    const line = within(table).getByText("Wallet-Nachahmung").closest("tr")!;
    expect(line.textContent).toContain("+0,020");
    const patterns = within(table).getByText("Marktmuster").closest("tr")!;
    expect(patterns.textContent).toContain("–");
    expect(patterns.textContent).not.toMatch(/[+−]0,0/);
    expect(document.body.textContent).toContain("4 von 31 Tagen");
    expect(document.body.textContent).toContain("1 gemeinsamer Fall");
  });

  it("schreibt Filter in die Adresse und fragt damit das Backend", async () => {
    nav.query = "delay=5&cost=stress";
    render(<StrategyResearch />);
    await screen.findAllByRole("table");
    const research = asked.filter((url) => url.includes("strategy-research"));
    expect(research[0]).toContain("delay=5");
    expect(research[0]).toContain("cost=stress");
    fireEvent.change(screen.getByLabelText("Einsatz"), {
      target: { value: "0.5" },
    });
    expect(nav.replace).toHaveBeenCalledWith(
      expect.stringContaining("size=0.5"),
      { scroll: false },
    );
    expect(nav.replace.mock.calls[0][0]).toContain("delay=5");
  });

  it("öffnet das Detail neben dem Vergleich und behält beim Schließen die Filter", async () => {
    nav.query = "delay=5&panel=detail:A";
    render(<StrategyResearch />);
    const dialog = await screen.findByRole("dialog");
    expect(
      await within(dialog).findByText("Vom Signal zum Ergebnis"),
    ).toBeTruthy();
    expect(dialog.textContent).toContain("Sicherheit nicht belegt");
    expect(dialog.textContent).toContain("Totalverlust");
    fireEvent.click(within(dialog).getByText("Zum Vergleich"));
    expect(nav.replace).toHaveBeenCalledWith(
      "/solana/strategy-research?delay=5",
      { scroll: false },
    );
  });

  it("übernimmt ein Feld der Sensitivität als Filter und zeigt identische Fälle", async () => {
    nav.query = "panel=sensitivity";
    render(<StrategyResearch />);
    const cell = await screen.findByRole("button", {
      name: /5 Sekunden, 0,10 SOL übernehmen/,
    });
    expect(cell.textContent).toContain("2 Fälle");
    fireEvent.click(screen.getByText("Identische Fälle"));
    expect(cell.textContent).toContain("1 F");
    fireEvent.click(cell);
    expect(nav.replace).toHaveBeenCalledWith(
      "/solana/strategy-research?delay=5",
      { scroll: false },
    );
  });

  it("nennt im Signalprotokoll den Ausschlussgrund und öffnet das Ereignis", async () => {
    nav.query = "panel=signals:A2&anzeige=excluded";
    render(<StrategyResearch />);
    const dialog = await screen.findByRole("dialog");
    expect(
      await within(dialog).findByText("Sicherheit nicht belegt"),
    ).toBeTruthy();
    expect(asked.some((a) => a.includes("show=excluded"))).toBe(true);
    fireEvent.click(
      within(dialog).getByRole("button", { name: /21\.12\.2026/ }),
    );
    expect(nav.push).toHaveBeenCalledWith(
      expect.stringContaining(encodeURIComponent(`signal:${KEY}`)),
      { scroll: false },
    );
  });

  it("sagt, warum nichts da ist", async () => {
    ANSWERS[""] = { available: false, reason: "PROTOCOL_NOT_FROZEN" };
    render(<StrategyResearch />);
    const said = await screen.findAllByText(/PROTOCOL_NOT_FROZEN|nicht/);
    // The research itself says it, not only the joint view above it.
    expect(
      said.some((node) => node.closest(".hb-strategy, #strategien") === null),
    ).toBe(true);
    expect(screen.queryByRole("table")).toBeNull();
    ANSWERS[""] = OVERVIEW;
  });
});

describe("Farbe der Sensitivität", () => {
  it("folgt dem Ergebnis je Position, nicht der Summe", () => {
    const base = { delay: 5, size: 100_000_000, same: CELL };
    const few = { ...CELL, ...base, positions: 1, net: -2e6, mean: -2e6 };
    const many = { ...CELL, ...base, positions: 50, net: -1e8, mean: -2e6 };
    expect(shade(few, "all")).toBe(shade(many, "all"));
    expect(shade({ ...few, positions: 0, mean: null }, "all")).toBeUndefined();
  });
});
