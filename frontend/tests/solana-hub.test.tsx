import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { IntelligenceHub } from "@/components/solana/ck/hub/area";
import { ceiling } from "@/components/solana/ck/hub/inflow";
import {
  ConspicuousGroup,
  MarketSignals,
  WalletFinder,
  WalletThreads,
} from "@/components/solana/ck/hub/linked";
import { OperationsArea } from "@/components/solana/ck/hub/operations";
import { SignalMarketTable } from "@/components/solana/ck/hub/signal-markets";
import { FiveStrategies } from "@/components/solana/ck/hub/strategies";
import { CockpitShell, MAIN } from "@/components/solana/ck/shell";
import { hubPath, LIFECYCLE } from "@/lib/intelligence";
import { STRATEGY } from "@/lib/signals";
import { readSolana, solanaTarget } from "@/lib/solana";
import { SERIES } from "@/lib/strategy";
import recorded from "./fixtures/hub.json";
import signals from "./fixtures/signals.json";

// The shapes were recorded from an isolated copy; every address and key in the
// fixture is synthetic.
const nav = vi.hoisted(() => ({
  path: "/solana/intelligence",
  query: "",
  push: vi.fn(),
  replace: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  usePathname: () => nav.path,
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

type Json = Record<string, unknown>;
const copy = () => structuredClone(recorded) as unknown as Record<string, Json>;
const BASE = "http://127.0.0.1:1";
const MINT = recorded.market.mint;
const WALLET = recorded.wallet.address;

let data = copy();
let asked: string[] = [];
let broken = new Set<string>();

beforeEach(() => {
  data = copy();
  asked = [];
  broken = new Set();
  nav.path = "/solana/intelligence";
  nav.query = "";
  vi.stubGlobal("localStorage", {
    getItem: () => null,
    setItem: () => undefined,
    removeItem: () => undefined,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      asked.push(input);
      const [path] = input.replace("/api/solana/", "").split("?");
      if ([...broken].some((name) => path === name))
        return new Response("{}", { status: 503 });
      const own = path.match(/^signal-intelligence\/(\w+)(\/.+)?$/);
      if (own)
        return Response.json(
          (signals as unknown as Json)[own[2] ? "detail" : own[1]] ?? {},
        );
      if (path === "intelligence") return Response.json(data.hub);
      const name = path.split("/")[1];
      // The run views of the frame are not what is tested here.
      if (!name) return new Response("{}", { status: 503 });
      return Response.json(data[name] ?? {});
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  nav.push.mockReset();
  nav.replace.mockReset();
});

const hrefs = (root: HTMLElement) =>
  [...root.querySelectorAll("a")].map((a) => a.getAttribute("href") ?? "");

describe("Lesen", () => {
  it("fragt Gleiches zur gleichen Zeit einmal, danach neu und nach einem Fehler wieder", async () => {
    const both = await Promise.all([
      readSolana("intelligence"),
      readSolana("intelligence"),
    ]);
    expect(both[0]).toBe(both[1]);
    expect(asked).toEqual(["/api/solana/intelligence"]);
    await readSolana("intelligence");
    expect(asked).toHaveLength(2);
    broken.add("intelligence");
    await expect(readSolana("intelligence")).rejects.toThrow("HTTP 503");
    broken.clear();
    await expect(readSolana("intelligence")).resolves.toBeTruthy();
  });
});

describe("Durchlass", () => {
  it("lässt jede Route der Leitstelle durch und nichts daneben", () => {
    const pass = (path: string, query = "") =>
      solanaTarget(path.split("/"), new URLSearchParams(query), BASE);
    for (const path of [
      "intelligence",
      "intelligence/inflow",
      "intelligence/activity",
      "intelligence/agents",
      "intelligence/quality",
      "intelligence/latency",
      "intelligence/efficiency",
      "intelligence/forward",
      "intelligence/operations",
      "intelligence/groups",
      "intelligence/markets",
      `intelligence/market/${MINT}`,
      `intelligence/wallet/${WALLET}`,
    ])
      expect(pass(path), path).toBeTruthy();
    for (const path of [
      "intelligence/restore",
      "intelligence/backup",
      "intelligence/market/x",
      "intelligence/..",
    ])
      expect(pass(path), path).toBeNull();
  });

  it("reicht die gelesenen Filter weiter", () => {
    const target = String(
      solanaTarget(
        ["intelligence", "activity"],
        new URLSearchParams({
          kind: "signal",
          before: "2026-12-29T09:00:00.000001+00:00",
          skip: "3",
          limit: "12",
        }),
        BASE,
      ),
    );
    for (const part of ["kind=signal", "skip=3", "limit=12", "before=2026"])
      expect(target).toContain(part);
  });

  it("verwirft unlesbare Werte ganz", () => {
    for (const query of ["skip=-1", "kind=order", "hours=999"])
      expect(
        solanaTarget(
          ["intelligence", "activity"],
          new URLSearchParams(query),
          BASE,
        ),
        query,
      ).toBeNull();
  });
});

describe("Navigation", () => {
  it("führt die sechs Bereiche in der vereinbarten Reihenfolge", () => {
    expect(MAIN.map((area) => area.title)).toEqual([
      "Leitstelle",
      "Market Intelligence",
      "Wallet Intelligence",
      "Strategy Research",
      "Signal Intelligence",
      "Betrieb & Budget",
    ]);
  });

  it("markiert den offenen Bereich und behält ältere Ansichten erreichbar", () => {
    nav.path = "/solana/operations";
    render(<CockpitShell>Inhalt</CockpitShell>);
    const current = document.querySelectorAll('a[aria-current="page"]');
    expect([...current].map((a) => a.getAttribute("href"))).toContain(
      "/solana/operations",
    );
    const all = hrefs(document.body);
    for (const area of MAIN) expect(all).toContain(area.href);
    expect(all).toContain("/solana/monitoring");
  });
});

describe("Leitstelle", () => {
  it("sagt, dass nichts qualifiziert und kein Handel frei ist", async () => {
    render(<IntelligenceHub />);
    expect(await screen.findByText(/Handel gesperrt/)).toBeTruthy();
    const card = screen.getByRole("region", { name: "Signal Intelligence" });
    const link = within(card).getByTitle(/^Qualifizierte Paper-Signale, von/);
    expect(link.querySelector("b")?.textContent).toBe("0");
    expect(card.textContent).toContain("getrennt gezählt");
    expect(screen.getByText(/Kein Signal hat bisher alle/)).toBeTruthy();
  });

  it("hat hinter jeder Kennzahl ein Ziel und keine Schaltfläche ohne Wirkung", async () => {
    render(<IntelligenceHub />);
    const cards = await screen.findByRole("group", {
      name: "Kennzahlen der Module",
    });
    expect(hrefs(cards)).toHaveLength(4 + 12);
    for (const href of hrefs(document.body))
      expect(href).toMatch(/^\/solana\//);
    for (const button of screen.getAllByRole("button"))
      expect(
        button.textContent || button.getAttribute("aria-label"),
      ).toBeTruthy();
    expect(screen.queryByText(/Demo/i)).toBeNull();
  });

  it("nennt nur ein gespeichertes Urteil bestanden, nie erfüllte Mindestzahlen", async () => {
    const items = (data.hub.strategies as Json).items as Json[];
    for (const item of items)
      for (const row of (item.progress as { forward: Json[] }).forward)
        row.met = true;
    render(<IntelligenceHub />);
    const card = await screen.findByRole("region", {
      name: "Strategy Research",
    });
    const passed = (within_: HTMLElement) =>
      within(within_)
        .getByTitle(/^Vorwärtsprüfung bestanden/)
        .querySelector("b")?.textContent;
    expect(passed(card)).toBe("0 / 5");
    cleanup();
    items[0].confirmed = true;
    render(<IntelligenceHub />);
    expect(
      passed(await screen.findByRole("region", { name: "Strategy Research" })),
    ).toBe("1 / 5");
  });

  it("bleibt lesbar, wenn der Marktbestand einen anderen Schemastand hat", async () => {
    data.hub.markets = {
      available: false,
      reason: "MARKET_SCHEMA_OTHER_VERSION",
    };
    render(<IntelligenceHub />);
    expect(await screen.findByText(/Handel gesperrt/)).toBeTruthy();
  });

  it("nennt einen ausgefallenen Speicher und zeigt die anderen weiter", async () => {
    data.hub.signals = { available: false, reason: "UNREACHABLE" };
    render(<IntelligenceHub />);
    const card = await screen.findByRole("region", {
      name: "Signal Intelligence",
    });
    expect(within(card).getByRole("status").textContent).toMatch(/erreichbar/i);
    expect(within(card).queryByTitle(/^Qualifizierte/)).toBeNull();
    const market = screen.getByRole("region", { name: "Market Intelligence" });
    expect(market.textContent).toContain("Dauerhaft aktive Märkte");
  });

  it("zeigt die höchsten Prioritäten als Liste und öffnet das Signal", async () => {
    render(<IntelligenceHub />);
    const box = (await screen.findByText("Priorisierte Signale")).closest(
      "section",
    )!;
    const rows = await vi.waitFor(() => {
      const found = box.querySelectorAll("ol > li");
      expect(found.length).toBeGreaterThan(0);
      return found;
    });
    expect(rows.length).toBeLessThanOrEqual(6);
    const first = signals.radar.items[0];
    fireEvent.click(within(rows[0] as HTMLElement).getByRole("button"));
    expect(
      [...nav.push.mock.calls, ...nav.replace.mock.calls].some(([url]) =>
        String(url).includes(`signal=${encodeURIComponent(first.key)}`),
      ),
    ).toBe(true);
    // The large radar is on the page of the signals; the hub leads there.
    expect(screen.queryByText("Signal-Radar")).toBeNull();
    expect(
      hrefs(box).some((x) => /^\/solana\/signal-intelligence\??$/.test(x)),
    ).toBe(true);
  });

  it("öffnet aus jeder Phase das gefilterte Archiv und lässt keine Phase weg", async () => {
    (data.hub.signals as { states: Json }).states.NEW_STATE = 3;
    render(<IntelligenceHub />);
    const steps = (await screen.findByText("Signal-Pipeline")).closest(
      "section",
    )!;
    expect(steps.querySelectorAll("li")).toHaveLength(LIFECYCLE.length + 1);
    expect(steps.textContent).toContain("NEW_STATE");
    for (const href of hrefs(steps))
      expect(href).toContain("/solana/signal-intelligence");
  });

  it("stellt fünf Bücher nebeneinander und addiert sie nicht", async () => {
    render(<IntelligenceHub />);
    const box = (await screen.findByText("Strategien im Vergleich")).closest(
      "section",
    )!;
    expect(box.querySelectorAll("tbody tr")).toHaveLength(5);
    expect(box.querySelector("tfoot")).toBeNull();
    expect(box.textContent).toContain("eine Summe gibt es nicht");
  });

  it("behält bei einem Ausfall den letzten Stand und sagt es", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<IntelligenceHub />);
    await screen.findByText(/Handel gesperrt/);
    broken.add("intelligence");
    await act(() => vi.advanceTimersByTimeAsync(31_000));
    expect(
      screen.getByText(/Leitstelle: Aktualisierung fehlgeschlagen/),
    ).toBeTruthy();
    expect(screen.getByText(/Handel gesperrt/)).toBeTruthy();
  });
});

describe("Dateneingang", () => {
  it("unterscheidet Pause, Lücke und Ruhe und erfindet keine Null", async () => {
    const buckets = data.inflow.buckets as Json[];
    Object.assign(buckets[0], { state: "NO_RECORDING", trades: null });
    render(<IntelligenceHub />);
    const chart = await screen.findByRole("group", { name: /Trades je 2 Min/ });
    const bars = chart.querySelectorAll(".hb-bars > span");
    expect(bars).toHaveLength(buckets.length);
    fireEvent.pointerEnter(bars[0]);
    const tip = chart.querySelector(".hb-tip")!;
    expect(tip.textContent).not.toMatch(/0 Trades/);
    fireEvent.pointerEnter(bars[1]);
    expect(chart.querySelector(".hb-tip")!.textContent).toContain(
      "nicht beobachtet",
    );
  });

  it("lässt sich mit Pfeiltasten lesen", async () => {
    render(<IntelligenceHub />);
    const chart = await screen.findByRole("group", { name: /Trades je 2 Min/ });
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    const last = chart.querySelector(".hb-tip")!.textContent;
    fireEvent.keyDown(chart, { key: "ArrowLeft" });
    expect(chart.querySelector(".hb-tip")!.textContent).not.toBe(last);
    fireEvent.blur(chart);
    expect(chart.querySelector(".hb-tip")).toBeNull();
  });

  it("fragt den gewählten Zeitraum beim Server", async () => {
    render(<IntelligenceHub />);
    const group = await screen.findByRole("group", {
      name: "Zeitraum des Dateneingangs",
    });
    fireEvent.click(within(group).getByText("6 h"));
    await vi.waitFor(() =>
      expect(asked.some((url) => url.includes("inflow?hours=6"))).toBe(true),
    );
  });

  it("rundet die Achse nach oben", () => {
    expect([0, 4, 5, 37, 401, 999].map(ceiling)).toEqual([
      4, 4, 5, 40, 500, 1000,
    ]);
  });
});

describe("Aktivitäten", () => {
  it("lädt genau hinter dem letzten Ereignis weiter und hält die Liste still", async () => {
    data.activity.next = {
      before: "2026-12-29T09:12:00.000001+00:00",
      skip: 2,
    };
    render(<IntelligenceHub />);
    const button = await screen.findByRole("button", {
      name: "Ältere anzeigen",
    });
    const older = structuredClone(data.activity);
    for (const item of older.items as Json[]) item.id = `older:${item.id}`;
    older.next = null;
    data.activity = older;
    fireEvent.click(button);
    const back = await screen.findByRole("button", {
      name: "Neueste anzeigen",
    });
    const url = asked.filter((x) => x.includes("activity")).at(-1)!;
    expect(url).toContain("skip=2");
    expect(url).toContain(
      encodeURIComponent("2026-12-29T09:12:00.000001+00:00"),
    );
    const feed = document.querySelector(".hb-feed")!;
    expect(feed.children).toHaveLength(12);
    fireEvent.click(back);
    expect(document.querySelector(".hb-feed")!.children).toHaveLength(6);
  });

  it("nennt die Quelle, die in der Liste fehlt", async () => {
    data.activity.missing = { signal: "UNREACHABLE" };
    render(<IntelligenceHub />);
    expect(await screen.findByText(/Signale fehlen in/)).toBeTruthy();
  });
});

describe("Betrieb & Budget", () => {
  it("steuert nichts: kein Knopf startet, stoppt, löscht oder stellt wieder her", async () => {
    render(<OperationsArea />);
    await screen.findByText("Dienste und Quellen");
    await screen.findByText("Größter Hebel", { exact: false });
    for (const button of screen.getAllByRole("button"))
      expect(button.textContent).not.toMatch(
        /start|stop|lösch|wiederherst|restore|erhöh|aktivier/i,
      );
  });

  it("zeigt eine Budgetpause als geplant und verschiedene Codestände", async () => {
    render(<OperationsArea />);
    const table = (await screen.findByText("Dienste und Quellen")).closest(
      "section",
    )!;
    const paused = [...table.querySelectorAll('[data-state="wait"]')];
    expect(paused.length).toBeGreaterThan(0);
    expect(table.textContent).toContain("Verschiedene Codestände in Betrieb");
    expect(table.textContent).toContain("Ohne eigene Versionsangabe");
    fireEvent.click(within(table).getByRole("button", { name: "Signale" }));
    expect(table.querySelectorAll("tbody tr")).toHaveLength(1);
  });

  it("nennt eine nicht eingerichtete Sicherung so und nicht aktuell", async () => {
    render(<OperationsArea />);
    const box = (await screen.findByText("Datensicherung")).closest("section")!;
    expect(box.textContent).toContain("nicht eingerichtet");
    expect(box.textContent).not.toContain("Aktuell");
  });

  const attempt = {
    id: "x",
    started_at: "2026-12-29T03:40:00+00:00",
    finished_at: "2026-12-29T03:41:00+00:00",
    state: "FAILED",
    error: "CHECKSUM_DIFFERS",
  };
  const backup = (more: Json): Json => ({
    available: true,
    reason: null,
    state: "OK",
    last_success: {
      id: "y",
      finished_at: "2026-12-28T03:40:00+00:00",
      age_seconds: 90_000,
      size_bytes: 69_600_000,
      datasets: [
        {
          key: "wallet",
          name: "Wallet-Speicher",
          modules: ["Wallet", "Strategie"],
          database: "w",
          schema_versions: {},
          size_bytes: 65_500_000,
          rows: 100,
          taken_at: "2026-12-28T03:40:00+00:00",
          held_by: null,
        },
      ],
    },
    last_attempt: { ...attempt, state: "OK", error: null },
    next_run_at: "2026-12-30T03:40:00+00:00",
    overdue: false,
    last_restore_check: null,
    free_bytes: 90e9,
    reserve_bytes: 40e9,
    total_bytes: 1e12,
    backups: 2,
    gaps: [],
    forecast: null,
    same_disk: true,
    warnings: [
      { code: "SAME_DISK", text: "Sicherung liegt auf derselben SSD" },
    ],
    ...more,
  });

  it("zeigt Erfolg, Grenze und fehlende Restore-Prüfung einer Sicherung", async () => {
    data.operations.backup = backup({});
    render(<OperationsArea />);
    const box = (await screen.findByText("Datensicherung")).closest("section")!;
    expect(box.textContent).toContain("Aktuell");
    expect(box.textContent).toContain("Letzte Restore-Prüfungkeine");
    expect(box.textContent).toContain("derselben SSD");
    expect(box.textContent).toContain("noch nicht belegt");
  });

  it("zeigt einen Fehlschlag auch neben einer älteren guten Sicherung", async () => {
    data.operations.backup = backup({ state: "FAILED", last_attempt: attempt });
    render(<OperationsArea />);
    const box = (await screen.findByText("Datensicherung")).closest("section")!;
    expect(box.textContent).toContain("Fehlgeschlagen");
    expect(box.textContent).toContain("CHECKSUM_DIFFERS");
  });

  it("trennt fachliche Ablehnung von fehlenden Daten", async () => {
    render(<OperationsArea />);
    const box = (
      await screen.findByText("Datenqualität und Beobachtungslücken")
    ).closest("section")!;
    const split = await within(box).findByRole("img");
    expect(split.getAttribute("aria-label")!.split(",")).toHaveLength(4);
    expect(box.textContent).toContain("Bestanden hätten sie damit noch nicht");
    fireEvent.click(within(box).getByText("7 Tage"));
    await vi.waitFor(() =>
      expect(asked.some((x) => x.includes("quality?hours=168"))).toBe(true),
    );
  });

  it("nennt den Prüftermin getrennt vom Ende des Zeitraums", async () => {
    const look = (data.forward.looks as Json[]).at(-1)!;
    Object.assign(look, {
      group: "si-d1:x",
      strategies: ["D"],
      hours: 24,
      window_until: "2026-12-30T15:01:06+00:00",
      earliest_at: "2026-12-31T18:01:06+00:00",
      state: "WAITING_FOR_MARKETS",
      missing_markets: 1,
    });
    render(<OperationsArea />);
    const box = (
      await screen.findByText("Vorwärtsprüfung und Prüftermine")
    ).closest("section")!;
    const row = (await within(box).findByText("Signalregel")).closest("tr")!;
    // Berlin winter time, not the server's UTC.
    expect(row.textContent).toMatch(/30\.12\..*16:01/);
    expect(row.textContent).toMatch(/31\.12\..*19:01/);
    expect(row.textContent).toContain("1 Märkte nicht berechnet");
  });

  it("hält live, verspätet und importiert in der Verzögerung auseinander", async () => {
    const step = { n: 3, median: 314, p95: 600, max: 824 };
    const part = data.latency.signals as Json;
    part.signals = 6;
    part.rows = ["LIVE", "HISTORY"].map((mode) => ({
      strategy: "A",
      mode,
      signals: 3,
      steps: { total: step },
    }));
    render(<OperationsArea />);
    const box = (await screen.findByText("Verzögerungen")).closest("section")!;
    expect(await within(box).findByText("live entschieden")).toBeTruthy();
    expect(within(box).getByText(/aus importierter Historie/)).toBeTruthy();
    expect(box.textContent).toContain("Anzeige: nicht gemessen");
  });
});

describe("Effizienz", () => {
  const open = async () => {
    render(<OperationsArea />);
    return (await screen.findByText("Effizienz der Beobachtung")).closest(
      "section",
    )!;
  };

  it("nennt Zeitabdeckung und lässt den Anteil an allen Trades unbekannt", async () => {
    const box = await open();
    expect(await within(box).findByText(/35,2\s%/)).toBeTruthy();
    expect(box.textContent).toContain("Anteil an allen Trades: unbekannt");
    expect(box.textContent).toMatch(/erst ab .* aufgezeichnet/);
  });

  it("hält rechtzeitige, abgelaufene und importierte Signale auseinander", async () => {
    const box = await open();
    const row = (
      await within(box).findByText("vor der Speicherung abgelaufen")
    ).closest("table")!;
    expect(row.textContent).toContain("aus importierter Historie");
    expect(row.textContent).toContain("vor Ablauf gespeichert");
  });

  it("kennzeichnet den Verfahrensvergleich als Simulation ohne laufende Regel", async () => {
    const box = await open();
    expect(
      await within(box).findByText(/^Simuliert, nicht gemessen/),
    ).toBeTruthy();
    expect(box.textContent).toContain("Außer dem Bestand läuft keine");
    expect(box.textContent).toContain("80 %: nicht erreicht");
  });

  it("hält Gemessenes, Nachgespieltes und Simuliertes auseinander", async () => {
    const box = await open();
    const stages = (
      await within(box).findByText(
        "Vom Ereignis bis zur gespeicherten Entscheidung",
      )
    ).closest("details")!;
    expect(stages.textContent).toContain("Betrieb gemessen");
    const text = box.textContent ?? "";
    expect(text).toContain("Schnelle Erkennung, nicht aktiv simuliert");
    expect(text).toContain("Schnelle Erkennung nachgespielt");
    expect(text).toContain("Ziele, keine Messwerte");
  });

  it("nennt die bindende Grenze und zählt Kandidaten je 1.000 Credits", async () => {
    const box = await open();
    const limits = (await within(box).findByText("Bindende Grenze")).closest(
      "table",
    )!;
    expect(limits.textContent).toContain("stündliche Freigabe erschöpft");
    const rows = within(box)
      .getByText("vollständig und rechtzeitig")
      .closest("tr")!;
    expect(rows.textContent).toMatch(/0\s*0\s*0$/);
  });

  it("zeigt ohne Bericht keine Nachweise und bietet nichts zum Schalten an", async () => {
    data.efficiency.evidence = {
      available: false,
      reason: "NO_SIMULATION_REPORT",
    };
    const box = await open();
    await within(box).findByText("Datenqualität und Nachweise");
    expect(within(box).queryByText("Sicherheitslesungen")).toBeNull();
    for (const button of within(box).queryAllByRole("button"))
      expect(button.textContent).toMatch(/^\d+ (h|Tage?)$/);
  });

  it("zeigt ohne Bericht keine Ersatzwerte und fragt 30 Tage an", async () => {
    data.efficiency.simulation = {
      available: false,
      reason: "NO_SIMULATION_REPORT",
    };
    const box = await open();
    expect(
      await within(box).findByText(/Es liegt kein Simulationsbericht vor/),
    ).toBeTruthy();
    fireEvent.click(within(box).getByRole("button", { name: "30 Tage" }));
    expect(
      asked.some((url) => url.endsWith("intelligence/efficiency?hours=720")),
    ).toBe(true);
  });
});

describe("Fünf Strategien", () => {
  it("trennt Exploration und Vorwärtsprüfung mit vier einzelnen Kriterien", async () => {
    render(<FiveStrategies value="D" onChange={() => undefined} />);
    expect(await screen.findByText(/^Explorativ/)).toBeTruthy();
    const ahead = screen
      .getByText(/^Vorwärtsprüfung: nur qualifizierte/)
      .closest("div")!;
    expect(ahead.querySelectorAll(".hb-budget li")).toHaveLength(4);
    for (const need of ["/ 150", "/ 60", "/ 20"])
      expect(ahead.textContent).toContain(need);
    expect(ahead.textContent).toContain("zählen nie");
  });

  it("nennt nur die Prüfungen, die für die Strategie gelten", async () => {
    render(<FiveStrategies value="C" onChange={() => undefined} />);
    const all = (await screen.findByText("Pflichtprüfungen")).closest(
      "details",
    )!;
    await within(all).findByText("Handelsplatz");
    expect(within(all).queryByText("Liquidität in USD")).toBeNull();
    expect(within(all).queryByText("Wallet-Historie")).toBeNull();
  });

  it("zeigt ohne gespeicherte Auswertung keine Null", async () => {
    const items = (data.hub.strategies as Json).items as Json[];
    const books = items[0].books as Record<string, Json>;
    for (const book of Object.values(books))
      for (const key of Object.keys(book)) book[key] = null;
    render(<FiveStrategies value="A" onChange={() => undefined} />);
    const row = (await screen.findAllByText("Beobachtungstage"))
      .map((x) => x.closest("tr"))
      .find(Boolean)!;
    expect(row.textContent).toBe("Beobachtungstageunbekanntunbekannt");
  });

  it("gibt jeder Strategie überall dieselbe Farbe", () => {
    for (const id of ["A", "B", "C"] as const)
      expect(STRATEGY[id].color).toBe(SERIES[id].color);
  });

  it("meldet die gewählte Strategie", async () => {
    const chosen = vi.fn();
    render(<FiveStrategies value="A" onChange={chosen} />);
    const group = await screen.findByRole("group", { name: "Strategie" });
    fireEvent.click(within(group).getByText("E"));
    expect(chosen).toHaveBeenCalledWith("E");
  });
});

describe("Navigation", () => {
  it("hat eine Navigationsspalte mit allen Wegen, nicht zwei", async () => {
    render(
      <CockpitShell>
        <p>Inhalt</p>
      </CockpitShell>,
    );
    expect(document.querySelectorAll("aside")).toHaveLength(1);
    const areas = screen.getByRole("navigation", { name: "Solana-Bereiche" });
    for (const item of MAIN) expect(hrefs(areas)).toContain(item.href);
    const product = screen.getByRole("navigation", { name: "Hauptnavigation" });
    expect(hrefs(product)).toEqual([
      "/",
      "/scout",
      "/solana/paper-trading",
      "/agents",
    ]);
  });
});

describe("Verknüpfungen", () => {
  it("zeigt nur Märkte mit Signalkandidaten und fragt jeden Filter beim Server", async () => {
    const open = vi.fn();
    render(<SignalMarketTable onOpen={open} />);
    await screen.findByText(/Märkten mit/);
    const group = screen.getByRole("group", {
      name: /Filter der Signalmärkte/,
    });
    expect(within(group).getAllByRole("button")).toHaveLength(4);
    fireEvent.click(within(group).getByText("Liquidität ab 250.000 USD"));
    await vi.waitFor(() =>
      expect(asked.some((x) => x.includes("filter=liquid"))).toBe(true),
    );
    const rows = await vi.waitFor(() => {
      const found = document.querySelectorAll("tbody tr");
      expect(found.length).toBeGreaterThan(0);
      return found;
    });
    fireEvent.click(within(rows[0] as HTMLElement).getByRole("button"));
    expect(open).toHaveBeenCalledWith(recorded.markets.items[0].mint);
  });

  it("schließt den USD-Filter ohne belegten Kurs und sagt warum", async () => {
    data.markets = { ...data.markets, usd_known: false };
    render(<SignalMarketTable onOpen={vi.fn()} />);
    await screen.findByText(/Märkten mit/);
    const button = screen.getByRole("button", {
      name: "Liquidität ab 250.000 USD",
    }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect(screen.getByText(/^USD-Filter: .*SOL\/USD-Kurs/)).toBeTruthy();
    fireEvent.click(button);
    expect(asked.some((x) => x.includes("filter=liquid"))).toBe(false);
  });

  it("führt vom Markt zu Signal und Wallet und von der Wallet zurück", async () => {
    render(<MarketSignals mint={MINT} />);
    await screen.findByText("Wallets in diesen Signalen");
    const out = hrefs(document.body);
    expect(out.some((x) => x.includes("signal="))).toBe(true);
    expect(
      out.some(
        (x) =>
          x.startsWith("/solana/wallets?wallet=") && x.includes("zurueck="),
      ),
    ).toBe(true);
    cleanup();
    render(<WalletThreads address={WALLET} />);
    await screen.findByText("Beobachtete Märkte");
    const back = hrefs(document.body);
    expect(back.some((x) => x.includes("market-intelligence?token="))).toBe(
      true,
    );
    expect(back.some((x) => x.includes(`wallet=${WALLET}`))).toBe(true);
  });

  it("nennt die Gruppe einen Hinweis und was dagegen spricht", async () => {
    render(<ConspicuousGroup />);
    expect(await screen.findByText(/^Dagegen spricht/)).toBeTruthy();
    expect(screen.getByText(/kein Nachweis einer gemeinsamen/)).toBeTruthy();
    expect(document.querySelectorAll("tbody tr")).toHaveLength(8);
    fireEvent.click(screen.getByRole("button", { name: /^Alle/ }));
    expect(document.querySelectorAll("tbody tr")).toHaveLength(
      recorded.groups.members.length,
    );
  });

  it("sucht nur nach einer lesbaren Adresse", () => {
    const wallet = vi.fn();
    render(<WalletFinder onWallet={wallet} />);
    const input = screen.getByRole("searchbox");
    fireEvent.change(input, { target: { value: "kein Mint" } });
    fireEvent.submit(input.closest("form")!);
    expect(wallet).not.toHaveBeenCalled();
    expect(input.getAttribute("aria-invalid")).toBe("true");
    fireEvent.change(input, { target: { value: ` ${WALLET} ` } });
    fireEvent.submit(input.closest("form")!);
    expect(wallet).toHaveBeenCalledWith(WALLET);
    fireEvent.click(screen.getByRole("button", { name: /Token|Markt/ }));
    expect(nav.push).toHaveBeenCalledWith(
      expect.stringContaining(`token=${WALLET}`),
    );
  });

  it("lässt leere Werte aus der Anfrage weg", () => {
    expect(
      hubPath("markets", { q: "", filter: "all", offset: 0 }),
    ).not.toContain("q=");
  });
});

describe("Rückkehr", () => {
  it("setzt die Stelle nur bei einer Rückkehr wieder", async () => {
    vi.useFakeTimers();
    const scrolled = vi.fn();
    vi.stubGlobal("scrollTo", scrolled);
    Object.defineProperty(document.documentElement, "scrollHeight", {
      configurable: true,
      value: 5_000,
    });
    const at = (path: string) => window.history.replaceState(null, "", path);
    at("/solana/intelligence");
    const view = render(<CockpitShell>a</CockpitShell>);
    vi.stubGlobal("scrollY", 900);
    fireEvent.scroll(window);
    at("/solana/wallets");
    nav.path = "/solana/wallets";
    view.rerender(<CockpitShell>b</CockpitShell>);
    await vi.advanceTimersByTimeAsync(6_000);
    expect(scrolled).not.toHaveBeenCalled();
    at("/solana/intelligence");
    nav.path = "/solana/intelligence";
    fireEvent.popState(window);
    // The page being left still scrolls; that is not the place to return to.
    vi.stubGlobal("scrollY", 0);
    fireEvent.scroll(window);
    view.rerender(<CockpitShell>a</CockpitShell>);
    await vi.advanceTimersByTimeAsync(6_000);
    expect(scrolled).toHaveBeenCalledWith({
      top: 900,
      behavior: "instant",
    });
  });
});
