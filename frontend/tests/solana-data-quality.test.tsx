import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { StrategyResearch } from "@/components/solana/ck/strategy/area";
import { headline } from "@/components/solana/ck/system-status";
import {
  bytes,
  EXIT_FAMILIES,
  EXIT_MARKETS,
  EXIT_METRICS,
  EXIT_SOURCES,
  EXIT_VARIANTS,
  exitValue,
  type ExitRow,
  type PartState,
  type SystemState,
} from "@/lib/data-quality";
import { solanaTarget } from "@/lib/solana";
import { panelOf } from "@/lib/strategy";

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

const AT = "2026-12-28T08:00:00+00:00";
const WALLET = "SyntheticRankA11111111111111111111111111111";
const MINT = "SyntheticMint1111111111111111111111111111111";
const KEY = "cd".repeat(32);

function row(code: string, net: number | null, extra = {}): ExitRow {
  return {
    code,
    name: code === "T60" ? "60 s" : code,
    rule: "Regeltext",
    family: "TIME",
    reference: code === "T60",
    longer: false,
    needs_traders: false,
    primary: false,
    figures:
      net === null
        ? { positions: 0, status: "NO_EVALUATED_POSITION" }
        : {
            positions: 4,
            status: "EVALUATED",
            net,
            mean: net / 4,
            hit_rate: 0.25,
            roi: net / 4e8,
            profit_factor: 0.5,
            max_drawdown: 9_000_000,
            turnover: 400_000_000,
            trading: 8_000_000,
            network: 1_000_000,
            priority: 1_000_000,
            slippage: 7_000_000,
            impact: 1_000_000,
          },
    signals: 10,
    entries: 5,
    exit_missing: 1,
    exit_missing_share: 0.2,
    worst_case_net: null,
    triggers: {},
    left_on_table_median: null,
    against_reference: {
      pairs: 4,
      losses_avoided: 3_000_000,
      gains_missed: 2_000_000,
      better: 1,
      worse: 3,
      difference: { status: "NOT_COMPUTABLE", reason: "TOO_FEW_TOKENS" },
    },
    forward: { positions: 0, net: null },
    ...extra,
  };
}

const POINT = { at: AT, net: 5, drawdown: 0, return: 0, n: 1 };
const EXITS = {
  available: true,
  protocol: "wi-exit-1:fixture",
  cutoff_at: AT,
  exits: [
    row("T60", -20_000_000),
    row("T120", 12_000_000),
    row("W_SALE", null, { family: "WALLET", primary: true }),
  ],
  warnings: ["DIFFERENT_CASE_COUNTS", "FEW_CASES"],
  curves: { T60: [POINT], W_SALE: [] },
  excursion: {
    cases: 4,
    mfe_median: 0.02,
    mae_median: -0.3,
    mfe_at_median: 40,
  },
  reach: {
    signals: 10,
    stages: { ENTRY_UNAVAILABLE: 6, RESEARCH_COMPLETE: 4 },
    gaps: { OBSERVATION_ENDED: 6 },
    gap_names: { OBSERVATION_ENDED: "Beobachtung endete vorher" },
    delay: 30,
  },
  validation: {
    hypotheses: [
      {
        variant: "A2",
        name: "A",
        exit: "W_SALE",
        exit_name: "Erster Verkauf",
        why: "Begründungstext",
      },
    ],
    horizons: [
      {
        hours: 24,
        due_at: AT,
        state: "VALIDATION_PENDING",
        evaluated_at: null,
        verdicts: {},
      },
      {
        hours: 168,
        due_at: AT,
        state: "EVALUATED",
        evaluated_at: AT,
        verdicts: { A2: "INSUFFICIENT_EVIDENCE" },
      },
    ],
  },
  options: { max_picked: 4 },
};
const CASES = {
  available: true,
  picked: ["T60", "W_SALE"],
  total: 1,
  offset: 0,
  limit: 25,
  cases: [
    {
      key: KEY,
      mint: MINT,
      signal_at: AT,
      wallet: WALLET,
      exits: {
        T60: { reason: "COUNTED", detail: "TIME", net: -5_000_000, held: 60 },
        W_SALE: {
          reason: "EXIT_TRADERS_NOT_PROVEN",
          detail: null,
          net: null,
          held: null,
        },
      },
      mfe: 0.1,
      mae: -0.6,
      seconds: 600,
    },
  ],
};
const steps = (signals: number, entry: number) => ({
  steps: [
    { key: "signals", name: "Signale erkannt", count: signals, lost: {} },
    {
      key: "security",
      name: "Sicherheit belegt",
      count: entry,
      lost: { SECURITY_UNKNOWN: signals - entry },
    },
    { key: "entry", name: "Einstieg", count: entry, lost: {} },
    {
      key: "exit",
      name: "Ausstieg",
      count: 1,
      lost: { OBSERVATION_ENDED: entry - 1 },
    },
    { key: "complete", name: "Verlauf", count: 0, lost: {} },
  ],
});
const FIGURES = {
  from: AT,
  to: AT,
  hours: 168,
  durations: {
    watches: 12,
    markets: 10,
    subscription_median: 120,
    subscription_max: 900,
    account_watches: 0,
    account_median: null,
    trade_span_median: 9,
    markets_with_trades: 40,
    continuous_median: 120,
    markets_reaching: { "120": 6, "300": 1 },
    end_reasons: {
      QUIET: { watches: 9, name: "Kein Handel", median_seconds: 130 },
    },
  },
  security: {
    markets: 3,
    markets_live: 0,
    readings: 5,
    verdicts: { UNKNOWN: 2, PASS: 3 },
  },
  capture: {
    trades: 100,
    wallets: 20,
    outage_seconds: 60,
    connected_seconds: 5_940,
    reconnects: 2,
  },
  funnel: { A2: steps(50, 20), B3_60: steps(8, 3), C: steps(2, 2) },
};
const QUALITY = {
  available: true,
  period: "30d",
  current: FIGURES,
  comparison: null,
  activation: {
    security: { enabled: false, day_credits: 100 },
    observation: { enabled: false, day_credits: 400 },
  },
  pools: {},
  gap_names: { OBSERVATION_ENDED: "Beobachtung endete vorher" },
  horizons: [120, 300, 3600],
  live_since: AT,
  exits_frozen: true,
};
const COSTS = {
  available: true,
  days: ["2026-12-27"],
  areas: [
    {
      key: "SECURITY",
      basis: "PLANNED",
      requests: 100,
      reserved: 100,
      expected: 100,
      cap: 100,
      connections: "keine",
      bytes: null,
      rows_per_day: null,
      insight: "Nutzen",
    },
  ],
  scenarios: [
    {
      key: "B",
      name: "Szenario",
      day_cap: 10_500,
      usual_day: 9_900,
      month_at_cap: 325_500,
      within_day: true,
      within_month: true,
      enrichment_items: 90,
      observed_after_signal: true,
      security_live: true,
      needs: ["F", "G"],
    },
  ],
  limits: { day: 20_000, month: 600_000, enrichment: 8_000, discovery: 2_000 },
  reserved: 9_000,
  per_result: { new_wallet: 18.1, evaluable_signal: null },
  today: { requests: 40, reserved: 4_900, expected: 1_300 },
  avoided: { days: 7, known: 238, cached: 7, listings: 13, requests: 900 },
  distinct_markets: null,
  calibration: {
    readings: {
      period: "2026-12-06/2027-01-06",
      need: "eine Ablesung",
      readings: 8,
      intervals: [
        {
          from: AT,
          to: AT,
          delta: 36,
          calls: 36,
          verdict: "SUPPORTS_BILLED_1",
        },
      ],
      now: {
        verdict: "AWAITING_DASHBOARD_READING",
        last_reading: 6_407,
        last_reading_at: AT,
        dashboard_if_billed_1: [12_767, 17_659],
        dashboard_if_worst_case: [39_119, 44_011],
      },
    },
    decision: null,
  },
  computed_at: AT,
};
function system(states: Record<string, PartState>, extra = {}) {
  return {
    available: true,
    at: AT,
    stale: false,
    overall: "HEALTHY",
    parts: Object.entries(states).map(([key, state]) => ({
      key,
      name: key,
      state,
      text: "Text",
      last_success: AT,
      code: null,
    })),
    incident: null,
    history: [
      {
        began_at: "2026-12-28T06:00:00+00:00",
        ended_at: "2026-12-28T06:12:00+00:00",
        parts: { discovery: { name: "Discovery-Verbindung" } },
      },
    ],
    facts: { last_trade: AT, credits_today: 10, credits_limit: 20_000 },
    transport: "OUTBOX",
    transport_reason: "NOT_APPROVED",
    maintenance_until: null,
    ...extra,
  } as Extract<SystemState, { available: true }>;
}

let answers: Record<string, unknown>;
let asked: string[] = [];
beforeEach(() => {
  asked = [];
  answers = {
    "strategy-research/exits": EXITS,
    "strategy-research/exits/cases": CASES,
    "strategy-research/quality": QUALITY,
    "strategy-research/costs": COSTS,
    "wallets/system": system({ controller: "HEALTHY", security: "DISABLED" }),
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      asked.push(input);
      const path = input.replace("/api/solana/", "").split("?")[0];
      return new Response(
        JSON.stringify(
          answers[path] ?? { available: false, reason: "Testkulisse" },
        ),
        { status: 200 },
      );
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

async function open(query: string) {
  nav.query = query;
  render(<StrategyResearch />);
  return screen.findByRole("dialog");
}

describe("Grenze zum Backend", () => {
  const target = (path: string, query = "") =>
    solanaTarget(
      path.split("/"),
      new URLSearchParams(query),
      "http://127.0.0.1:1",
    );

  it("lässt jeden angebotenen Wert des Exit-Vergleichs durch und nichts anderes", () => {
    const offered: [string, string][] = [
      ...EXIT_VARIANTS.map(([v]) => ["variant", v] as [string, string]),
      ...Object.keys(EXIT_FAMILIES).map(
        (v) => ["family", v] as [string, string],
      ),
      ...Object.keys(EXIT_MARKETS).map(
        (v) => ["market", v] as [string, string],
      ),
      ...Object.keys(EXIT_SOURCES).map(
        (v) => ["evidence", v] as [string, string],
      ),
      ["sample", "complete"],
      ["sample", "all"],
      ["pick", "T60,W_SALE,R10,M_LIQ"],
      ["lead", WALLET],
    ];
    for (const [key, value] of offered)
      expect(
        target("strategy-research/exits", `${key}=${value}`)?.searchParams.get(
          key,
        ),
      ).toBe(value);
    for (const wrong of [
      "pick=a;b",
      "pick=T1,T2,T3,T4,T5",
      "market=x",
      "url=http://x",
    ])
      expect(target("strategy-research/exits", wrong)?.search).toBe("");
    for (const path of [
      "strategy-research/exits/cases",
      "strategy-research/quality",
      "strategy-research/costs",
      "wallets/system",
    ])
      expect(target(path)).not.toBeNull();
    expect(target("strategy-research/exits/other")).toBeNull();
    expect(target("wallets/system/run")).toBeNull();
  });

  it("kennt die neuen Ansichten", () => {
    for (const kind of ["exits", "quality", "costs", "system"])
      expect(panelOf(kind)).toEqual({ kind });
  });
});

describe("Exit-Vergleich", () => {
  it("rechnet jede Kennzahl aus dem gelieferten Wert und lässt Fehlendes fehlen", () => {
    const priced = row("T60", -20_000_000);
    const found = EXIT_METRICS.map(([m]) => exitValue(priced, m));
    expect(found).toEqual([-20_000_000, -5_000_000, 0.025, 9_000_000, 0.8]);
    expect(exitValue(row("X", null), "net")).toBeNull();
    expect(exitValue(row("X", null), "fees")).toBeNull();
  });

  it("warnt bei ungleichen Fallzahlen und zeigt unbelegte Exits nicht als null", async () => {
    const dialog = await open("panel=exits");
    const table = await within(dialog).findByRole("table", {
      name: /je Exit-Regel/,
    });
    expect(dialog.textContent).toContain("Unterschiedliche Fallzahlen.");
    const line = within(table).getByText("W_SALE").closest("tr")!;
    expect(line.textContent).toContain("–");
    expect(line.textContent).not.toMatch(/0,000 ?0/);
    expect(
      within(table).getByText("60 s").closest("tr")!.textContent,
    ).toContain("−0,020");
    const cases = await within(dialog).findByRole("table", {
      name: /Einzelfälle/,
    });
    expect(cases.textContent).toContain("Verkäufe der Wallets nicht belegt");
    expect(dialog.textContent).toContain("Prüfung steht aus");
    expect(dialog.textContent).toContain("zu wenig Daten");
  });

  it("fragt standardmäßig identische Fälle ab und führt jeden Filter in der Adresse", async () => {
    const dialog = await open("panel=exits&delay=60&regel=C&markt=migrated");
    await within(dialog).findByRole("table", { name: /je Exit-Regel/ });
    const call = asked.find((a) => a.includes("/exits?"))!;
    for (const part of [
      "variant=C",
      "sample=complete",
      "delay=60",
      "market=migrated",
    ])
      expect(call).toContain(part);
    fireEvent.click(within(dialog).getByRole("button", { name: "Alle Fälle" }));
    expect(nav.replace.mock.calls.at(-1)![0]).toContain("faelle=all");
    fireEvent.change(within(dialog).getByLabelText("Exit-Familie"), {
      target: { value: "LOSS" },
    });
    expect(nav.replace.mock.calls.at(-1)![0]).toContain("familie=LOSS");
    fireEvent.click(within(dialog).getByLabelText("T120 in der Kurve zeigen"));
    expect(decodeURIComponent(nav.replace.mock.calls.at(-1)![0])).toContain(
      "exits=T60,W_SALE,T120",
    );
  });

  it("nimmt nur eine echte Wallet-Adresse als Filter", async () => {
    const dialog = await open("panel=exits");
    const field = within(dialog).getByLabelText("Wallet");
    fireEvent.change(field, { target: { value: "kaputt" } });
    const apply = within(dialog).getByRole("button", { name: "Anwenden" });
    expect((apply as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(field, { target: { value: WALLET } });
    fireEvent.click(apply);
    expect(nav.replace.mock.calls.at(-1)![0]).toContain(`folgt=${WALLET}`);
  });
});

describe("Datenqualität", () => {
  it("zeigt Stufen mit Ausschlussgründen und trennt Abonnement von Trade-Spanne", async () => {
    const dialog = await open("panel=quality");
    expect(
      await within(dialog).findByText("Vom Signal zum bewertbaren Fall"),
    ).toBeTruthy();
    const text = dialog.textContent!;
    expect(text).toContain("Sicherheit nicht belegt 30");
    expect(text).toContain("Beobachtung endete vorher 19");
    expect(text).toContain("20 · 40 %");
    expect(text).toContain("Abonnement je Markt, Median2 min");
    expect(text).toContain("Erster bis letzter Trade, Median9 s");
    expect(text).toContain("keiner aus dem laufenden Betrieb");
    expect(text).toContain("0 von 10"); // 60 minutes: none, not hidden
    expect(text).toContain("nicht freigegeben");
  });

  it("stellt vorher und nachher getrennt gegenüber", async () => {
    answers["strategy-research/quality"] = {
      ...QUALITY,
      comparison: {
        before: FIGURES,
        after: {
          ...FIGURES,
          hours: 24,
          security: { ...FIGURES.security, markets_live: 7 },
        },
      },
    };
    const dialog = await open("panel=quality");
    const table = await within(dialog).findByRole("table", {
      name: /vor und nach/,
    });
    const line = within(table)
      .getByText("Im Betrieb geprüfte Märkte je Tag")
      .closest("tr")!;
    expect(
      within(line)
        .getAllByRole("cell")
        .map((c) => c.textContent),
    ).toEqual(["0", "7"]);
  });
});

describe("Kosten", () => {
  it("trennt reserviert, geschätzt und belegt und erfindet kein Ergebnis", async () => {
    const dialog = await open("panel=costs");
    expect(await within(dialog).findByText("Belegte Kosten")).toBeTruthy();
    const text = dialog.textContent!;
    expect(text).toContain("Reserviert4.900");
    expect(text).toContain("Geschätzte Abrechnung1.300");
    expect(text).toContain("Noch verfügbar15.100");
    expect(text).toContain("12.767 bis 17.659");
    expect(text).toContain("Ablesung fehlt");
    expect(text).toContain("kein Ergebnis");
    expect(text).toContain("nicht aufgezeichnet");
    expect(text).toContain("(geplant)");
  });
});

describe("Systemstatus", () => {
  it("wird nie pauschal grün, wenn ein Teil ausfällt oder die Überwachung schweigt", () => {
    const good = system({ a: "HEALTHY", b: "DISABLED" });
    expect(headline(good).evidence).toBe("measured");
    for (const state of [
      "ERROR",
      "STALE",
      "STOPPED",
      "DEGRADED",
      "RECOVERING",
    ] as const) {
      const found = headline(system({ a: "HEALTHY", b: state }));
      expect(found.evidence).toBe("missing");
      expect(found.text).toBe("Gestört: b");
    }
    expect(headline({ ...good, stale: true }).text).toContain("unbekannt");
    expect(headline(system({ a: "WAITING_FOR_BUDGET" })).text).toContain(
      "planmäßig",
    );
  });

  it("nennt je Teil Zustand und letzten Erfolg, dazu den Verlauf der Störungen", async () => {
    const dialog = await open("panel=system");
    const table = await within(dialog).findByRole("table", {
      name: "Zustand je Komponente",
    });
    expect(table.textContent).toContain("Nicht aktiv");
    expect(table.textContent).toContain("28.12.2026");
    const past = within(dialog).getByRole("table", {
      name: "Beendete Störungen",
    });
    expect(past.textContent).toContain("12 Min.");
    expect(past.textContent).toContain("Discovery-Verbindung");
  });

  it("sagt, dass der Zustand unbekannt ist, wenn keine Überwachung läuft", async () => {
    answers["wallets/system"] = {
      available: false,
      reason: "MONITOR_NOT_RUNNING: no state",
    };
    const dialog = await open("panel=system");
    expect(await within(dialog).findByText("Zustand unbekannt.")).toBeTruthy();
    expect(within(dialog).queryByText("In Ordnung")).toBeNull();
  });
});

it("schreibt Größen lesbar und Unbekanntes als unbekannt", () => {
  expect(bytes(216_037_043)).toBe("216 MB");
  expect(bytes(null)).toBe("unbekannt");
});
