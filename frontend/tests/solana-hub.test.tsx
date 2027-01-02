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
let held: Promise<void> | null = null; // what the next answers wait for

beforeEach(() => {
  data = copy();
  asked = [];
  broken = new Set();
  held = null;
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
      const [path, query] = input.replace("/api/solana/", "").split("?");
      if (held) await held;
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
      const answer = data[name] ?? {};
      const hours = new URLSearchParams(query).get("hours");
      return Response.json(
        // The server names the period it answers for.
        hours && "hours" in answer
          ? { ...answer, hours: Number(hours) }
          : answer,
      );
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

describe("Zeitraum", () => {
  it.each([
    ["Effizienz der Beobachtung", "30 Tage", "efficiency", OperationsArea],
    ["Verzögerungen", "1 h", "latency", OperationsArea],
    [
      "Datenqualität und Beobachtungslücken",
      "7 Tage",
      "quality",
      OperationsArea,
    ],
    ["Dateneingang", "2 h", "inflow", IntelligenceHub],
  ] as const)(
    "zeigt in „%s“ unter „%s“ nie die Zahlen eines anderen",
    async (title, choice, name, Area) => {
      const { container } = render(<Area />);
      const own = () =>
        [...container.querySelectorAll("section")].find(
          (x) => x.querySelector("h2, h3")?.textContent === title,
        )!;
      const figures = () => own().querySelector(".sr-kept");
      const pick = (what: string) =>
        fireEvent.click(within(own()).getByRole("button", { name: what }));
      await waitFor(() => expect(figures()).toBeTruthy());
      let go = () => {};
      held = new Promise((resolve) => (go = () => resolve()));
      pick(choice);
      expect(figures()).toBeNull();
      await act(async () => {});
      expect(figures()).toBeNull();
      go();
      held = null;
      await waitFor(() => expect(figures()).toBeTruthy()); // its own answer
      broken.add(`intelligence/${name}`);
      pick("24 h");
      await within(own()).findByText(/konnte nicht gelesen werden/);
      expect(figures()).toBeNull();
    },
  );
});

describe("Effizienz", () => {
  type Report = {
    day: {
      pauses: { seconds: Json | null };
      limits: { rows: Record<string, Json> };
      candidates: { rows: Record<string, Json> };
      credits: Json;
    };
    stages: Record<"operated" | "fast", { rows: Json[] }>;
  };
  const evidence = () =>
    (data.efficiency as unknown as { evidence: Report }).evidence as Report & {
      day: { pauses: { seconds: Json } };
    };
  const open = async () => {
    render(<OperationsArea />);
    return (await screen.findByText("Effizienz der Beobachtung")).closest(
      "section",
    )!;
  };

  it("nennt Zeitabdeckung und lässt den Anteil an allen Trades unbekannt", async () => {
    (data.efficiency.observation as Json).complete = false;
    const box = await open();
    expect(await within(box).findByText(/35,3\s%/)).toBeTruthy();
    expect(box.textContent).toContain("Anteil an allen Trades: unbekannt");
    expect(box.textContent).toMatch(/erst ab .* aufgezeichnet/);
  });

  it("hält rechtzeitige, abgelaufene und importierte Signale auseinander", async () => {
    const box = await open();
    const row = (
      await within(box).findByText("Entscheidung erst nach Ablauf")
    ).closest("table")!;
    expect(row.textContent).toContain("Belege erst nachträglich eingelesen");
    // For the entry after the storing, not for the storing itself: that is the table above.
    expect(row.textContent).toContain("auch der Einstieg läge vor Ablauf");
    // Within the bounds of a run nobody can tell: a row of its own, never in time.
    expect(row.textContent).toContain("gültiger Einstieg daher offen");
    expect(box.textContent).toContain("8 zeitlich unsicher");
  });

  it("nennt einen nur zum Teil aufgezeichneten Tag unvollständig", async () => {
    (evidence().day as unknown as Json).state = "PARTIALLY_RECORDED";
    const box = await open();
    const head = await within(box).findByText(/^Budget und Pausen/);
    expect(head.textContent).toBe("Budget und Pausen gemessen, unvollständig");
  });

  it("zählt jedes Signal, das in der Tabelle der Abschnitte fehlt", async () => {
    const own = evidence().stages.operated as unknown as {
      before_the_service: number;
      rows: { class: string; signals: number }[];
    };
    own.before_the_service = 1_171;
    own.rows.forEach((row) => {
      if (row.class !== "LIVE") row.signals = 0;
    });
    own.rows.find((row) => row.class !== "LIVE")!.signals = 106;
    const box = await open();
    await within(box).findByText(
      /Hier fehlen 1\.171 von davor und 106, von denen ein Trade erst nachträglich eingelesen wurde/,
    );
  });

  it("nennt jede nicht durchgeführte Prüfung so", async () => {
    const plan = (data.efficiency as unknown as { method: Json }).method
      .holdout as Json;
    for (const reason of ["TOO_FEW_CASES", "OUTAGES_UNKNOWN"]) {
      plan.reason = reason;
      const box = await open();
      const line = await within(box).findByText(
        /Unabhängige Prüfung der gewählten Regeln/,
      );
      expect(line.textContent).toContain(": nicht durchgeführt, ");
      cleanup();
    }
  });

  it("lässt jeden Zeitraum der Seite durch", () => {
    for (const hours of [1, 6, 24, 168, 720])
      expect(
        solanaTarget(
          ["intelligence", "efficiency"],
          new URLSearchParams({ hours: `${hours}` }),
        )?.search,
      ).toBe(`?hours=${hours}`);
  });

  it("verschweigt nicht, was vor dem Start des Dienstes live kam", async () => {
    const rows = (data.efficiency as unknown as { signals: { rows: Json[] } })
      .signals.rows;
    rows.forEach((row, n) => (row.before_operation = n ? 0 : 7_301));
    const box = await open();
    const [first, second] = (
      await within(box).findByText("Live empfangen, seit der Dienst läuft")
    )
      .closest("table")!
      .querySelectorAll("tbody tr");
    expect(first.textContent).toContain("dazu 7.301 vor seinem Start");
    expect(second.textContent).not.toContain("vor seinem Start");
  });

  it("verwechselt empfangen, rechtzeitig und unsicher nicht", async () => {
    const own = data.efficiency as unknown as { signals: { rows: Json[] } };
    Object.assign(own.signals.rows[0], {
      live: 119,
      in_time: 7,
      in_time_open: 8,
    });
    const box = await open();
    const head = await within(box).findByText(
      "Eingang bis Speicherung, Median",
    );
    const cells = [
      ...head.closest("table")!.querySelector("tbody tr")!.children,
    ].map((x) => x.textContent);
    expect(cells[1]).toBe("119dazu 22 vor seinem Start");
    expect(cells[2]).toBe("78 zeitlich unsicher"); // 7, and 8 below it
  });

  it("zeigt erreichbar, nicht und unbekannt je in seiner Spalte", async () => {
    const own = data.efficiency as unknown as {
      evidence: { reach: { rows: Record<string, Json> } };
    };
    own.evidence.reach.rows.FAST = {
      A: { YES: 31, NO: 394, UNKNOWN: 5, NO_PRICE: 325 },
    };
    const box = await open();
    const block = (
      await within(box).findByText("Einstieg 30 Sekunden nach der Speicherung")
    ).closest("details")!;
    const fast = [...block.querySelectorAll("table")].at(-1)!;
    expect(
      [...fast.querySelectorAll("tbody td")]
        .slice(1, 4)
        .map((x) => x.textContent),
    ).toEqual(["31", "394", "5"]);
  });

  it("sagt, welche Zielstufe nur im Mittel erreicht wäre", async () => {
    const own = data.efficiency as unknown as { simulation: Json };
    own.simulation.targets = [
      {
        share: 0.6,
        state: "SIMULATED_REACHED",
        by: ["S13"],
        by_the_mean_only: ["S4"],
      },
    ];
    const box = await open();
    await within(box).findByText("Warum Beobachtungen endeten");
    expect(box.textContent).toContain(
      "höchstens einer von zwanzig ist schwächer",
    );
    expect(box.textContent).toContain(
      "60 %: simuliert erreicht (S13), nur im Mittel: S4",
    );
  });

  it("nennt Signale ohne nachgesehene Lesungen nicht als solche ohne eine", async () => {
    const own = (
      evidence() as unknown as {
        safety: { operated: Json & { by_signal: Json } };
      }
    ).safety.operated;
    Object.assign(own, { signals: 1185, not_looked_up: 350 });
    own.by_signal.never = 1028;
    const box = await open();
    const head = await within(box).findByText("Sicherheitslesungen");
    const text = head.parentElement!.textContent!.replace(/\s+/g, " ");
    expect(text).toContain(
      "1.028 von 1.185 Signalen dieser Märkte hatten nie eine. Bei 350 Signalen anderer Märkte wurde nicht nachgesehen.",
    );
  });

  it("nennt je Gruppe jede Bedingung, die ihre Zahl anlegt", async () => {
    const box = await open();
    const text = box.textContent!.replace(/\s+/g, " ");
    for (const name of [
      "Ausführbar heißt",
      "Explorativ bepreisbar heißt",
      "Erreichbar heißt",
    ])
      expect(text.split(name)[1].split(".")[0]).toMatch(
        /rechtzeitig gespeichert, Belege vorher da, Einstieg 30 Sekunden nach der Speicherung .*in der Gültigkeit/,
      );
  });

  it("nennt eine Beobachtung ohne Unterbrechung kein volles Fenster", async () => {
    const box = await open();
    const text = box.textContent!.replace(/\s+/g, " ");
    expect(text).toContain(
      "Märkten wurden irgendwann fünf Minuten ohne Unterbrechung beobachtet. Ob dabei Trades fehlten, sagt das nicht.",
    );
  });

  it("rundet von zwei Schranken jede zu ihrer Seite", async () => {
    const { rows } = data.efficiency.signals as { rows: Json[] };
    Object.assign(rows[0], {
      receipt_to_stored_at_least: { n: 9, p50: 446.7 },
      receipt_to_stored: { n: 9, p50: 622.2, p75: 700.1, p95: 800, p99: 900 },
    });
    const box = await open();
    expect(box.textContent).toContain("7 min 26 s bis 10 min 23 s");
    expect(box.textContent).toContain("P75 11 min 41 s");
  });

  it("nennt keinen Anteil mindestens, der größer ist als belegt", async () => {
    const own = evidence().stages.operated.rows.find(
      (x) => x.class === "LIVE" && x.strategy === "A",
    )!;
    Object.assign(own.within as Json, { "10": 0.0625, validity: 0.9688 });
    const fast = evidence().stages.fast.rows.find(
      (x) => x.class === "LIVE" && x.strategy === "A",
    )!;
    Object.assign(fast.within as Json, { "10": 0.0625, validity: 0.29 });
    const box = await open();
    const head = (await within(box).findAllByText("Median, höchstens"))[0];
    const row = head.closest("table")!.querySelector("tbody tr")!;
    expect(row.textContent).toContain("6,2 %");
    expect(row.textContent).toContain("96,8 %");
    // No bound: to the nearest one.
    expect(box.textContent).toContain("6,3 %");
  });

  it("nennt im Betrieb als höchste Dauer keine kleinere", async () => {
    const own = evidence().stages.operated.rows.find(
      (x) => x.class === "LIVE" && x.strategy === "A",
    )!;
    Object.assign(own.total as Json, { p50: 626.7, p95: 3_064.3 });
    const box = await open();
    const head = (await within(box).findAllByText("Median, höchstens"))[0];
    const row = head.closest("table")!.querySelector("tbody tr")!;
    expect(row.textContent).toContain("10 min 27 s");
    expect(row.textContent).toContain("51 min 5 s");
  });

  it("trennt Ausführbares, nur Bepreisbares und Unsicheres je Vergleichsgruppe", async () => {
    const box = await open();
    const table = (await within(box).findByText("Vergleichsgruppe")).closest(
      "table",
    )!;
    const rows = [...table.querySelectorAll("tbody tr")];
    const fast = rows.find((x) => x.textContent?.startsWith("G2"))!;
    const cells = [...fast.querySelectorAll("td")].map((x) => x.textContent);
    expect(cells[0]).toContain("simuliert");
    // Everything found by either: part of it was never measured in the operation.
    expect(
      rows.find((x) => x.textContent?.startsWith("G0"))!.textContent,
    ).toMatch(/beide zusammen, teils gemessen, teils simuliert/);
    expect(
      rows.find((x) => x.textContent?.startsWith("G1"))!.textContent,
    ).toContain("Betrieb, gemessen");
    expect(cells[3]).toBe("0"); // qualified
    expect(cells[4]).toMatch(/^0/); // somebody could have acted on it
    expect(cells[5]).toMatch(/^256.*29 unsicher/); // only has a price
    expect(box.textContent).toContain("Das ist kein Signal, dem jemand hätte");
    expect(box.textContent).toMatch(
      /In keiner Gruppe: 579 gespeicherte Signale/,
    );
  });

  it("nennt ohne Angabe keine Zahl der Signale außerhalb der Gruppen", async () => {
    (data.efficiency.method as Json).not_comparable = null;
    const box = await open();
    await within(box).findByText("Vergleichsgruppe");
    expect(box.textContent).not.toContain("In keiner Gruppe");
  });

  it("nennt bei jeder Variante Anfragen, Freigabe und offene Prüfungen", async () => {
    const box = await open();
    const table = (
      await within(box).findByText("Anfragen je Tag, höchstens")
    ).closest("table")!;
    const row = (key: string) =>
      [...table.querySelectorAll("small")]
        .find((x) => x.textContent === key)!
        .closest("tr")!.textContent!;
    expect(row("S13")).toContain("Freigabe nötig, erlaubt sind 49");
    expect(row("S13")).toContain("Prüfungen offen");
    expect(row("S13")).toMatch(/höchstens .*, nicht geprüft/);
    // What is decided in time is a span too, where other things would have been known.
    expect(row("S13")).toMatch(/339höchstens 399/);
    expect(row("S7")).not.toMatch(/21[67][^ ]*höchstens/);
    expect(row("S13@49")).toContain("freigegeben sind 49");
    expect(row("S0")).toContain("innerhalb der bestehenden Grenzen");
    expect(box.textContent).toContain("Explorativ:");
    expect(box.textContent).toContain("Es ist hier nicht vergleichbar");
  });

  it("vertauscht weder Zahl und Obergrenze noch Betrieb und Simulation", async () => {
    const { simulation, evidence } = data.efficiency as unknown as {
      simulation: { rows: Record<string, { mean: number }>[] };
      evidence: {
        windows: Record<string, { strategies: Record<string, Json> }>;
      };
    };
    const first = simulation.rows.find((x) => String(x.key) === "S13")!;
    for (const [name, mean] of [
      ["decided", 1111],
      ["decided_possible", 2222],
      ["checkable", 33.3],
      ["checkable_possible", 44.4],
    ] as const)
      first[name] = { ...first[name], mean };
    evidence.windows.operated.strategies.A.signals = 5111;
    evidence.windows.fast.strategies.A.signals = 5222;
    const box = await open();
    const table = (
      await within(box).findByText("Anfragen je Tag, höchstens")
    ).closest("table")!;
    const row = [...table.querySelectorAll("small")]
      .find((x) => x.textContent === "S13")!
      .closest("tr")!.textContent!;
    expect(row).toMatch(/1\.111höchstens 2\.222/);
    expect(row).toMatch(/33,3.*höchstens 44,4, nicht geprüft/);
    const block = (name: RegExp) =>
      [...box.querySelectorAll("h4")].find((x) => name.test(x.textContent!))!
        .parentElement!.textContent;
    expect(block(/^Betrieb/)).toContain("5.111");
    expect(block(/^Schnelle Erkennung/)).toContain("5.222");
  });

  it("stellt jede Zahl unter ihren eigenen Namen", async () => {
    // Every figure its own value: one in the place of another would show.
    const own = data.efficiency as unknown as {
      observation: Json & { coverage: Json };
      evidence: {
        windows: {
          operated: {
            strategies: Record<string, { lengths: Record<string, Json> }>;
          };
        };
        stages: Record<"operated" | "fast", { rows: Json[] }>;
      };
      method: {
        groups: Json[];
        lookahead: Json & { rows: Json[] };
        obstacles: Record<string, { rows: Json[] }>;
      };
      simulation: { rows: Json[] };
    };
    Object.assign(own.observation, {
      usable_trades: 6101,
      trades: 6102,
      new_wallets: 6103,
      wallets: 6104,
    });
    Object.assign(own.observation.coverage, {
      market_hours: 61.5,
      market_hours_with_trades: 61.6,
    });
    Object.assign(own.evidence.windows.operated.strategies.A.lengths["300"], {
      before_the_signal: 6111,
      PROVABLE_AT_DECISION: 6112,
    });
    Object.assign(own.evidence.stages.operated.rows[0], {
      class: "LIVE",
      total: { p50: 11, p95: 22 },
      within: { "10": 0.33, validity: 0.44 },
    });
    Object.assign(own.method.groups[0], {
      signals: 6121,
      independent: 6122,
      qualified: 6123,
      executable: { yes: 6124, no: 1, unknown: 6125 },
      exploratory: { yes: 6126, no: 1, unknown: 6127 },
    });
    Object.assign(own.method.lookahead.rows[0], {
      used: 6131,
      CONFIRMED: 6132,
      POSSIBLE: 6133,
      NO_PROOF: 6134,
    });
    Object.assign(own.method.obstacles.OPERATED.rows[0], {
      affected: 6141,
      alone: 6142,
      if_removed: { fully_checkable: 6143, without_a_refusal: 6144 },
    });
    (own.simulation.rows[0] as Json).time_share = {
      mean: 0.511,
      low: 0.522,
      high: 0.533,
    };
    const box = await open();
    await within(box).findByText("Vergleichsgruppe");
    const text = box.textContent!;
    expect(text).toMatch(/Auswertbare Tradesvon 6\.102 empfangenen6\.101/);
    expect(text).toMatch(/Neue Walletsvon 6\.104 aktiven6\.103/);
    expect(text).toMatch(/Marktstundendavon 61,6 mit Trades61,5/);
    expect(text).toMatch(/51,1\s%52,2\s% bis 53,3\s%/);
    const cells = (part: string) =>
      [...box.querySelectorAll("tr")]
        .find((x) => x.textContent!.includes(part))!
        .querySelectorAll("td");
    const read = (part: string) =>
      [...cells(part)].map((x) => x.textContent).slice(1);
    expect(read("6.111").slice(1, 3)).toEqual(["6.111", "6.112"]);
    expect(read("6.121")).toEqual([
      "6.121",
      "6.122",
      "6.123",
      expect.stringMatching(/^6\.124.*6\.125 unsicher/),
      expect.stringMatching(/^6\.126.*6\.127 unsicher/),
    ]);
    expect(read("6.131")).toEqual(["6.131", "6.132", "6.133", "6.134"]);
    expect(read("6.141").slice(0, 3)).toEqual(["6.141", "6.142", "6.143"]);
    expect(read("22 s").slice(1)).toEqual([
      "11 s",
      "22 s",
      expect.stringMatching(/^33/),
      expect.stringMatching(/^44/),
    ]);
  });

  it("stellt auch Pausen, Vergleiche, Ursachen und Verfahren an ihren Platz", async () => {
    const own = data.efficiency as unknown as {
      observation: Json & { coverage: { at_least: Json } };
      signals: { classes: Json; rows: (Json & { by_class: Json })[] };
      evidence: {
        day: { pauses: { seconds: Json } };
        windows: {
          markets: Json;
          markets_seen: number;
          states: Record<string, string>;
          operated: {
            strategies: Record<string, { lengths: Record<string, Json> }>;
          };
        };
        reach: { operated: Json };
        safety: { orders: Json[] };
      };
      method: { slower: Record<string, Json> };
      simulation: { rows: Json[] };
    };
    Object.assign(own.observation.coverage.at_least, {
      "60": 7001,
      "300": 7002,
    });
    Object.assign(own.signals.rows[0], { live: 7011 });
    own.signals.rows[0].by_class = { ON_TIME: 7012, LATE: 7013 };
    own.evidence.day.pauses.seconds = { RECONNECT: 7, UNKNOWN: 8, STOPPED: 9 };
    own.evidence.windows.markets = { "300": 7021 };
    own.evidence.windows.markets_seen = 7022;
    Object.assign(own.evidence.windows.operated.strategies.A.lengths["300"], {
      TECHNICAL_BREAK: 7031,
      WATCH_BEGAN_LATER: 7032,
      BUDGET_PAUSE: 1,
      NOT_OBSERVED: 1,
      UNKNOWN: 1,
      ENDED_BY_RULE: 1,
    });
    Object.assign(own.evidence.reach.operated, { compared: 7041, all: 7042 });
    Object.assign(own.evidence.safety.orders[0], {
      credits: 7051,
      before: 7052,
      in_time: 7053,
      signals: 7054,
    });
    Object.assign(own.method.slower.ASSUMED, {
      found: 7061,
      in_time: 7062,
      lost: 7063,
    });
    const mean = (value: number) => ({ mean: value, low: 1, high: 9999 });
    Object.assign(own.simulation.rows[0], {
      key: "ROW",
      usable_trades: mean(7071),
      decided: mean(7072),
      decided_possible: mean(7072),
      at_least_300: mean(7073),
      timely_possible: mean(7074),
      requests: mean(7075),
      most_requests: 7076,
      credits: mean(7077),
    });
    const box = await open();
    await within(box).findByText("Vergleichsgruppe");
    const text = box.textContent!;
    expect(text).toMatch(/Fünf Minuten am Stück[^0-9]*7\.002/);
    expect(text).toMatch(
      /Technisch unterbrochen: 7 s\. Ursache unbekannt: 8 s\. Angehalten: 9 s/,
    );
    expect(text).toContain("7.021 von 7.022 beobachteten");
    expect(text).toMatch(/Verglichen sind 7\.041 von 7\.042/);
    const cells = (part: string) =>
      [
        ...[...box.querySelectorAll("tr")]
          .find((x) => x.textContent!.includes(part))!
          .querySelectorAll("td"),
      ].map((x) => x.textContent);
    expect(cells("7.011")[1]).toBe("7.011dazu 22 vor seinem Start");
    expect(cells("7.012")).toEqual(
      expect.arrayContaining([own.signals.classes.ON_TIME, "7.012"]),
    );
    expect(cells("7.013")).toEqual(
      expect.arrayContaining([own.signals.classes.LATE, "7.013"]),
    );
    // The most frequent cause, by its own name.
    expect(cells("7.032").at(-1)).toBe(
      `${own.evidence.windows.states.WATCH_BEGAN_LATER} (7.032)`,
    );
    expect(cells("7.051").slice(1)).toEqual([
      "7.051",
      "7.052 von 7.054",
      "7.053 von 7.054",
    ]);
    expect(cells("7.061").slice(1)).toEqual(["7.061", "7.062", "7.063"]);
    const row = [...box.querySelectorAll("small")]
      .find((x) => x.textContent === "ROW")!
      .closest("tr")!;
    const at = (name: string) =>
      row.querySelector(`td[data-label="${name}"]`)!.textContent;
    expect(at("Auswertbare Trades")).toBe("7.071");
    expect(at("Rechtzeitig entschieden")).toMatch(/^7\.072/);
    expect(at("Beobachtungen ab fünf Minuten")).toBe("7.073");
    expect(at("Zeitlich noch möglich")).toMatch(/^7\.074/);
    expect(at("Anfragen je Tag, höchstens")).toMatch(/^7\.076/);
    expect(at("Credits")).toBe("7.077");
  });

  it("nennt, für wie viele eine Dauer gilt und welche Signale fehlen", async () => {
    const own = data.efficiency as unknown as {
      signals: { rows: Json[] };
      evidence: {
        stages: { operated: Json & { rows: Json[] } };
      };
    };
    const { operated } = own.evidence.stages;
    operated.before_the_service = 8001;
    const live = operated.rows.find((x) => x.class === "LIVE")!;
    Object.assign(live, { signals: 8011 });
    live.total = { ...(live.total as Json), n: 8012 - 2 };
    own.signals.rows[0].missing_moments = 8021;
    const box = await open();
    await within(box).findByText("Vergleichsgruppe");
    const text = box.textContent!;
    expect(text).toContain("8.011Dauer nur von 8.010");
    expect(text).toContain(
      "seit dem Start des Signaldienstes. Hier fehlen 8.001 von davor",
    );
    expect(text).toContain("ohne 8.021, deren Ende nicht belegt ist");
    // Where every end is known nothing is left out, and nothing is said.
    expect(text.match(/Dauer nur von/g)).toHaveLength(
      1 +
        operated.rows.filter(
          (x) =>
            x !== live &&
            x.class === "LIVE" &&
            (x.total as { n: number }).n < (x.signals as number),
        ).length,
    );
    expect(text.match(/deren Ende nicht belegt ist/g)).toHaveLength(1);
  });

  it("sagt, was später bekannte Belege änderten und was im Weg steht", async () => {
    const box = await open();
    const look = (
      await within(box).findByText(
        "Belege, die erst nach dem angegebenen Zeitpunkt entstanden",
      )
    ).closest("details")!;
    expect(look.textContent).toContain("ändern sich 0 Urteile");
    const way = within(box)
      .getByText("Was einer vollständigen Prüfung im Weg steht")
      .closest("details")!;
    expect(way.textContent).toContain("Zeilen überschneiden sich");
    expect(way.textContent).toContain("alles ohne neue Quelle");
    expect(box.textContent).toContain("zu wenig ungesehene Daten");
  });

  it("sagt, was nicht vergleichbar ist und welche Prüfung nicht mehr geht", async () => {
    const method = (
      data.efficiency as unknown as {
        method: { lookahead: Json; holdout: Json };
      }
    ).method;
    method.lookahead.verdict_not_comparable = 3;
    method.holdout.reason = "RULE_NOT_REPRODUCIBLE";
    const box = await open();
    await within(box).findByText("Vergleichsgruppe");
    expect(box.textContent).toContain(
      "bei 72 Signalen fehlt dann der Auslöser (bei 7 davon auch",
    );
    expect(box.textContent).toContain("3 Urteile sind nicht vergleichbar");
    expect(box.textContent).toContain("nicht mehr nachstellbar");
    expect(box.textContent).not.toContain("zu wenig ungesehene Daten");
  });

  it("zeigt, wo das Modell danebenliegt, und was der Prüfung noch fehlt", async () => {
    const own = data.efficiency as unknown as {
      method: { lookahead: Json; holdout: Json };
      simulation: Json;
    };
    const half = (ratio: number) => ({
      usable_trades: { measured: 100, simulated: 100 * ratio, ratio },
    });
    own.simulation.validation = { tuning: half(0.81), evaluation: half(0.77) };
    own.method.lookahead.trigger_gone_at_both = 25;
    own.method.holdout.needs_its_own_recording = true;
    own.method.holdout.explored = {
      usable_trades_per_1000: 75,
      usable_trades_per_1000_s0: 100,
    };
    const box = await open();
    const model = (
      await within(box).findByText("Wie gut das Modell den Bestand trifft")
    ).closest("details")!;
    expect(model.textContent).toMatch(/Auswertbare Trades je Tag0,810,77/);
    expect(model.textContent).toMatch(/Marktstunden je Tag––/);
    expect(box.textContent).toContain("bei 25 davon auch zu Beginn des Laufs");
    expect(box.textContent).toContain("Die Regel müsste dafür selbst");
    // Both sides come from the model: the running operation was never one of them.
    expect(box.textContent).toMatch(
      /in der Simulation ein Kriterium: 25 % weniger auswertbare Trades je Credit als die simulierte heutige Regel/,
    );
  });

  it("verträgt eine ältere Schnittstelle, ohne etwas zu versprechen", async () => {
    const own = data.efficiency as unknown as {
      method?: unknown;
      simulation: Json;
      signals: { rows: Json[] };
    };
    delete own.method;
    delete own.simulation.primary;
    for (const row of own.simulation.rows as Json[]) {
      delete row.checkable_possible;
      delete row.checks;
    }
    for (const row of own.signals.rows) {
      delete row.in_time_open;
      delete row.receipt_to_stored_at_least;
    }
    const box = await open();
    await within(box).findByText("Verfahrensvergleich");
    expect(box.textContent).toContain("Verfahrensvergleich nicht verfügbar");
    expect(box.textContent).toContain("Unsicherheit nicht angegeben");
    expect(box.textContent).not.toContain("keiner zeitlich unsicher");
    // Without the lower bound the upper one is called what it is.
    expect(box.textContent).toMatch(/höchstens \d+ min/);
    expect(box.textContent).not.toMatch(/undefined|NaN|Invalid/);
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

  it("nennt Zeiten des Betriebs Schranken, simulierte nicht", async () => {
    const box = await open();
    const stages = (
      await within(box).findByText(
        "Vom Ereignis bis zur gespeicherten Entscheidung",
      )
    ).closest("details")!;
    const [running, fast] = [...stages.querySelectorAll("table")].map((table) =>
      [...table.querySelectorAll("th")].map((x) => x.textContent),
    );
    expect(running).toEqual([
      "Strategie",
      "Signale",
      "Median, höchstens",
      "P95, höchstens",
      "binnen 10 s, mindestens",
      "in der Gültigkeit, mindestens",
    ]);
    expect(fast.join()).not.toMatch(/höchstens|mindestens/);
    // What was only read in afterwards has no way to time.
    const own = evidence().stages.operated.rows as Json[];
    const live = own.filter((row) => row.class === "LIVE").length;
    expect(own.length).toBeGreaterThan(live);
    expect(
      stages.querySelectorAll("table")[0].querySelectorAll("tbody tr"),
    ).toHaveLength(live);
  });

  it("macht aus fehlenden Werten keine Null", async () => {
    const own = evidence();
    for (const row of own.stages.operated.rows as Json[]) {
      row.total = { ...(row.total as Json), p50: null, p95: null };
      row.within = { ...(row.within as Json), "10": null, validity: null };
    }
    own.day.credits.in_window = null;
    for (const row of Object.values(own.day.limits.rows) as Json[])
      row.seconds = null;
    for (const row of Object.values(own.day.candidates.rows) as Json[])
      row.per_1000 = null;
    const observed = data.efficiency.observation as unknown as {
      coverage: Json;
    };
    observed.coverage.longest_pause_seconds = null;
    for (const row of (data.efficiency.signals as unknown as { rows: Json[] })
      .rows)
      row.receipt_to_stored = { n: 0, p50: null, p75: null, p95: null };
    const box = await open();
    const table = (title: string) =>
      within(box).getByText(title).closest("table")!;
    await within(box).findByText("Bindende Grenze, abgeleitet");
    for (const row of table("Median, höchstens").querySelectorAll("tbody tr"))
      expect(
        [...row.querySelectorAll("td")].slice(2).map((x) => x.textContent),
      ).toEqual(["unbekannt", "unbekannt", "–", "–"]);
    for (const row of table("Bindende Grenze, abgeleitet").querySelectorAll(
      "tbody tr",
    ))
      expect(row.lastElementChild!.textContent).toBe("unbekannt");
    for (const row of table("je 1.000 Credits").querySelectorAll("tbody tr"))
      expect(row.lastElementChild!.textContent).toBe("unbekannt");
    expect(box.textContent).toContain("unbekannt reservierte Credits");
    for (const row of table(
      "Live empfangen, seit der Dienst läuft",
    ).querySelectorAll("tbody tr"))
      expect(row.lastElementChild!.textContent).toMatch(/ bis –.*kein Fall/);
    expect(
      within(box).getByText("Längste Pause").closest("tr")!.textContent,
    ).toMatch(/–$/);
  });

  it("nennt jede Art von Pause und rät ohne Budgetdaten keine", async () => {
    const pauses = evidence().day.pauses;
    pauses.seconds.STOPPED = 7_200;
    const box = await open();
    expect(await within(box).findByText(/Angehalten: 2 h/)).toBeTruthy();
    cleanup();
    (pauses as { seconds: Json | null }).seconds = null;
    const again = await open();
    expect(
      await within(again).findByText(/Ohne Budgetdaten sind Pausen nicht/),
    ).toBeTruthy();
    expect(again.textContent).not.toContain("Technisch unterbrochen");
  });

  it("nennt an jeder Stelle, woher eine Zahl kommt", async () => {
    const groups = (
      data.efficiency as unknown as { method: { groups: Json[] } }
    ).method.groups;
    groups[0].side = "SOMETHING_NEW";
    const box = await open();
    const block = async (title: string) =>
      [
        ...(await within(box).findByText(title))
          .closest("details")!
          .querySelectorAll("h4"),
      ].map((x) => x.textContent);
    expect(await block("Einstieg 30 Sekunden nach der Speicherung")).toEqual([
      "Betrieb geschätzt",
      "Schnelle Erkennung, nicht aktiv simuliert",
    ]);
    const way = await block("Was einer vollständigen Prüfung im Weg steht");
    expect(way[0]).toMatch(/gemessen$/);
    expect(way[1]).toMatch(/simuliert$/);
    expect(box.textContent).toContain("Herkunft unbekannt");
    expect(box.textContent).toContain("davon unabhängig, höchstens");
  });

  it("zählt den Gewinn erst ab dem Start des Dienstes", async () => {
    const method = (data.efficiency as unknown as { method: Json }).method;
    method.since_service = {
      from: "2026-12-29T15:00:28+00:00",
      before: 612,
      rows: [
        {
          strategy: "D",
          signals: 64,
          in_time_running: 61,
          in_time_running_open: 2,
          in_time_fast: 63,
        },
        {
          strategy: "A", // an older report did not say how many were open
          signals: null,
          in_time_running: 7,
          in_time_running_open: null,
          in_time_fast: 109,
        },
      ],
    };
    const title =
      "Was eine schnellere Erkennung seit dem Start des Signaldienstes ändert";
    const own = (await within(await open()).findByText(title)).closest(
      "details",
    )!;
    expect(own.textContent).toContain("612 ältere zählen hier nicht");
    expect(
      [...own.querySelectorAll("tbody td")].slice(1).map((x) => x.textContent),
    ).toEqual([
      "64",
      "61, 2 unsicher",
      "63",
      "A Wallet-Nachahmung",
      "unbekannt",
      "7, Unsicherheit nicht angegeben",
      "109",
    ]);
    cleanup();
    delete method.since_service; // an older report: no other figure in its place
    const bare = (await within(await open()).findByText(title)).closest(
      "details",
    )!;
    expect(bare.textContent).toContain("trennt die Zeit vor dem Dienst nicht");
    expect(bare.querySelector("table")).toBeNull();
  });

  it("nennt die bindende Grenze und zählt Kandidaten je 1.000 Credits", async () => {
    const box = await open();
    const limits = (
      await within(box).findByText("Bindende Grenze, abgeleitet")
    ).closest("table")!;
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
    data.efficiency.method = {
      available: false,
      reason: "NO_SIMULATION_REPORT",
    };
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
