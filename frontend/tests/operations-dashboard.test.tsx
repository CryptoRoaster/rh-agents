import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { OperationsProvider } from "@/components/console/operations";
import { KpiRow } from "@/components/console/kpi-card";
import { ActivityFeed } from "@/components/console/activity-feed";
import { AgentNetwork } from "@/components/console/agent-network";
import { AgentOverview } from "@/components/console/agent-card";
import {
  MarketAnalytics,
  OpenPositions,
  RecentTrades,
  RiskDistribution,
} from "@/components/console/lower-panels";
import { TopBar } from "@/components/console/top-bar";
import { eventKind, eventText } from "@/lib/operations";
import type { PilotView } from "@/lib/paper-trading";
import FIXTURE from "./fixtures/agents-api.json";
import {
  MINT_A,
  book,
  catalogOf,
  pilotView,
  position,
  roles,
} from "./fixtures/pilot-view";

const nav = vi.hoisted(() => ({ query: "", replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  nav.query = "";
  nav.replace.mockReset();
  window.localStorage.clear();
});

type Table = Record<string, unknown>;

// Serves the paper-trading API (and the agents registry) from a table; any
// other path is a 404. Every call is recorded to prove reads only.
function serve(table: Table, failing: Record<string, number> = {}) {
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    void init;
    const url = new URL(String(input), "http://cockpit.test");
    if (url.pathname === "/api/agents")
      return new Response(JSON.stringify(FIXTURE.registry), { status: 200 });
    if (/^\/api\/agents\/offline\/runs\/[^/]+$/.test(url.pathname))
      return new Response(JSON.stringify(FIXTURE.run), { status: 200 });
    const path = url.pathname.replace(/^\/api\/solana\//, "");
    if (path in failing) return new Response("{}", { status: failing[path] });
    if (!(path in table)) return new Response("{}", { status: 404 });
    return new Response(JSON.stringify(table[path]), { status: 200 });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function withPilots(views: PilotView[], running: string[] = []): Table {
  const table: Table = { "paper-trading": catalogOf(views, running) };
  for (const v of views) table[`paper-trading/${v.id}`] = v;
  return table;
}

function show(node: ReactNode) {
  return render(<OperationsProvider>{node}</OperationsProvider>);
}

function readOnly(fetch: ReturnType<typeof serve>) {
  expect(fetch.mock.calls.length).toBeGreaterThan(0);
  for (const [, init] of fetch.mock.calls) {
    expect(init?.method ?? "GET").toBe("GET");
    expect(init?.body ?? null).toBeNull();
  }
}

// A running pilot's interim state: one book with a position whose exit is
// still pending, provisional figures and a fresh live state.
function running(overrides: Partial<PilotView> = {}): PilotView {
  return pilotView({
    id: "stream-paper-pilot-07",
    number: 7,
    recompute: { status: "LIVE" },
    books: [
      book("AGENTS", [position("AGENTS", "OPEN", null)]),
      book("FLOW_MOMENTUM", [position("FLOW_MOMENTUM", "CLOSED", -5_000_000)]),
      book("FIRST_SECURE_INSTANT", []),
    ],
    status: {
      ...pilotView().status,
      phase: "RUNNING",
      ended_at: null,
      stream_end: null,
      progress: {
        elapsed_seconds: 600,
        planned_seconds: 1800,
        remaining_seconds: 1200,
        fraction: 1 / 3,
        observation_end_at: "2026-12-18T16:30:00+00:00",
        basis: "synthetic",
      },
    } as PilotView["status"],
    live: {
      phase: "RUNNING",
      as_of: "2026-12-18T16:10:00+00:00",
      written_at: "2026-12-18T16:10:00+00:00",
      interval_seconds: 5,
      rows: 321,
      flushes: 120,
      journal_dropped: 0,
      feed_started_at: "2026-12-18T16:00:00+00:00",
      feed_run_seconds: 1800,
      problem: null,
      provisional: true,
      final_only: ["replay", "study"],
      counters: "AS_WRITTEN_BY_THE_RUNNER",
      age_seconds: 3,
      stale: false,
      stale_after_seconds: 30,
    },
    agents: {
      ...pilotView().agents!,
      state: "INTERIM",
      roles: roles("INTERIM"),
    },
    network: { edges: [], note: "synthetic", active: true },
    ...overrides,
  });
}

describe("Operatives Dashboard: Datenbindung", () => {
  it("zeigt die Kennzahlen des gewählten Piloten statt Demowerten", async () => {
    const fetch = serve(withPilots([pilotView()]));
    const { container } = show(<KpiRow />);
    await screen.findByText("Beendet");
    const kpi = (name: string) =>
      container.querySelector(`[data-kpi="${name}"]`) as HTMLElement;
    expect(kpi("Runner").textContent).toMatch(/PILOT03/);
    expect(kpi("Net PnL").textContent).toMatch(/\+0[,.]022/);
    expect(kpi("Net PnL").textContent).toMatch(/FLOW \+0[,.]016/);
    expect(kpi("Trades").textContent).toMatch(/1 \/ 1 \/ 0/);
    expect(kpi("Market").textContent).toMatch(/404/);
    expect(kpi("Credits").textContent).toMatch(/280/);
    expect(kpi("Credits").textContent).toMatch(/321/);
    // no demo figures survive
    expect(container.textContent).not.toMatch(/\$|USDT|Demo/);
    readOnly(fetch);
  });

  it("zeigt Trades und ungelöste Positionen aus den Büchern", async () => {
    serve(withPilots([pilotView()]));
    show(
      <>
        <RecentTrades />
        <OpenPositions />
      </>,
    );
    const trades = await screen.findByRole("region", {
      name: "Letzte Paper-Trades",
    });
    expect(within(trades).getAllByText("KAUF")).toHaveLength(3);
    expect(within(trades).getAllByText("VERKAUF")).toHaveLength(2);
    const open = screen.getByRole("region", {
      name: "Offene und ungelöste Positionen",
    });
    expect(within(open).getByText("UNGELÖST")).toBeTruthy();
    expect(within(open).getByText("nicht belegt")).toBeTruthy();
  });

  it("zeigt Marktbeobachtung und Ressourcen gegen die Laufgrenzen", async () => {
    serve(withPilots([pilotView()]));
    const { container } = show(
      <>
        <MarketAnalytics />
        <RiskDistribution />
      </>,
    );
    await screen.findByText("Kandidaten im Pool");
    const market = container.querySelector("#analytics") as HTMLElement;
    expect(market.textContent).toMatch(/404/);
    expect(market.textContent).toMatch(/Liquidität unter Minimum/);
    const resources = container.querySelector("#resources") as HTMLElement;
    expect(resources.textContent).toMatch(/9 \/ 12/);
    expect(resources.textContent).toMatch(/280 \/ 321/);
  });
});

describe("Operatives Dashboard: Agenten", () => {
  it("zeigt je Rolle Aufgabe, Entscheidungen, Urteil und Blockade im Pilot", async () => {
    serve(withPilots([pilotView()]));
    const { container } = show(<AgentOverview />);
    await screen.findByRole("heading", { name: "PULSE" });
    await waitFor(() =>
      expect(container.querySelectorAll(".agent-pilot")).toHaveLength(10),
    );
    const card = container.querySelector("#agent-pulse") as HTMLElement;
    const pilot = card.querySelector(".agent-pilot") as HTMLElement;
    expect(pilot.textContent).toMatch(/Im Pilot ausgewertet · PILOT03/);
    expect(pilot.textContent).toMatch(/Synthetische Aufgabe von PULSE/);
    expect(pilot.textContent).toMatch(/NOT_TRIGGERED \(10\)/);
    expect(pilot.textContent).toMatch(/9× Einstieg/);
    // clickable to the detail views
    expect(
      within(card).getByRole("link", { name: "PULSE" }).getAttribute("href"),
    ).toBe("/agents#pulse");
    expect(
      within(pilot)
        .getByRole("link", { name: /Im Pilot ansehen/ })
        .getAttribute("href"),
    ).toBe("/solana/paper-trading?pilot=stream-paper-pilot-03");
    // the offline registry findings stay below
    expect(card.querySelector(".agent-state")).not.toBeNull();
    expect(container.textContent).toMatch(/kein Agent läuft/);
  });

  it("markiert Rollen im laufenden Piloten als vorläufig, nicht als Prozesse", async () => {
    const live = running();
    serve(withPilots([live], [live.id]));
    const { container } = show(<AgentOverview />);
    await waitFor(() =>
      expect(container.querySelectorAll(".agent-pilot")).toHaveLength(10),
    );
    expect(container.textContent).toMatch(/Vorläufig im laufenden Piloten/);
    expect(container.textContent).toMatch(/keine eigenständigen Prozesse/);
  });

  it("zählt im Netzwerk die Entscheidungen je Rolle; Fluss nur bei laufendem Pilot", async () => {
    serve(withPilots([pilotView()]));
    const { container, unmount } = show(<AgentNetwork />);
    await screen.findByText(/PILOT03 · aufgezeichnet/);
    const diagram = screen.getByRole("img");
    expect(within(diagram).getAllByText("12")).toHaveLength(10);
    expect(
      container.querySelector(".network-panel")?.getAttribute("data-active"),
    ).toBe("false");
    expect(container.querySelector(".is-flowing")).toBeNull();
    expect(container.textContent).toMatch(/keine zehn laufenden Prozesse/);
    unmount();
    const live = running();
    serve(withPilots([live], [live.id]));
    const again = show(<AgentNetwork />);
    await screen.findByText("Datenfluss im laufenden Pilot");
    expect(again.container.querySelector(".is-flowing")).not.toBeNull();
  });

  it("zeigt keinen Fluss, wenn der Zwischenstand veraltet ist", async () => {
    const stale = running({
      network: { edges: [], note: "synthetic", active: false },
    });
    serve(withPilots([stale], [stale.id]));
    const { container } = show(<AgentNetwork />);
    await screen.findByText(/PILOT07 · aufgezeichnet/);
    expect(container.querySelector(".is-flowing")).toBeNull();
  });
});

describe("Operatives Dashboard: Aktivität", () => {
  it("listet echte Ereignisse, neueste zuerst, filterbar nach Akteur", async () => {
    serve(withPilots([pilotView()]));
    show(<ActivityFeed />);
    const list = await screen.findByRole("list", {
      name: "Ereignisse, neueste zuerst",
    });
    const items = within(list).getAllByRole("listitem");
    expect(items.map((i) => i.dataset.kind)).toEqual([
      "RUN_ENDED",
      "PAPER_SELL",
      "PAPER_BUY",
      "AGENT_VERDICT",
      "SECURITY_REJECTED",
      "TOKEN_DISCOVERED",
    ]);
    expect(items[1].textContent).toMatch(/Virtueller Verkauf/);
    expect(items[1].textContent).toMatch(/netto \+0[,.]022/);
    expect(items[3].textContent).toMatch(/FUSE nicht negativ/);
    expect(items[4].textContent).toMatch(/Sicherheit abgelehnt/);
    expect(screen.getByText("aufgezeichnet")).toBeTruthy();
    fireEvent.change(
      screen.getByRole("combobox", { name: "Aktivität nach Akteur filtern" }),
      { target: { value: "PAPER" } },
    );
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
  });

  it("kennzeichnet den Zwischenstand eines laufenden Piloten als LIVE", async () => {
    const live = running();
    serve(withPilots([live], [live.id]));
    show(<ActivityFeed />);
    expect(await screen.findByText("LIVE · vorläufig")).toBeTruthy();
  });

  it("benennt jede Ereignisart des Auftrags", () => {
    for (const kind of [
      "TOKEN_DISCOVERED",
      "CANDIDATES_SCREENED",
      "SECURITY_CONFIRMED",
      "SECURITY_REJECTED",
      "SETUP_DETECTED",
      "AGENT_VERDICT",
      "PAPER_BUY",
      "PAPER_SELL",
      "RUN_ENDED",
    ])
      expect(eventKind(kind)).not.toBe(kind);
    expect(
      eventText({
        at: "x",
        kind: "CANDIDATES_SCREENED",
        actor: "RUNNER",
        code: "SCREEN",
        tone: "info",
        candidates: 30,
        passed: 1,
        chosen: MINT_A,
        refusals: [["MAYHEM_CURVE", 20]],
      }),
    ).toMatch(/30 Kurven geprüft, 1 bestanden, gewählt .* Mayhem-Kurve 20/);
  });
});

describe("Operatives Dashboard: laufender Pilot", () => {
  it("zeigt offene Positionen als offen und das Portfolio als nicht belegbar", async () => {
    const live = running();
    serve(withPilots([live], [live.id]));
    const { container } = show(
      <>
        <KpiRow />
        <OpenPositions />
      </>,
    );
    await screen.findByText("Läuft");
    const kpi = (name: string) =>
      container.querySelector(`[data-kpi="${name}"]`) as HTMLElement;
    expect(kpi("Runner").textContent).toMatch(/Zwischenstand aktuell/);
    expect(kpi("Paper Portfolio").textContent).toMatch(/nicht belegbar/);
    expect(kpi("Net PnL").textContent).toMatch(/kein Trade/);
    expect(kpi("Net PnL").textContent).toMatch(/FLOW -0[,.]005/);
    expect(screen.getByText("OFFEN")).toBeTruthy();
    expect(container.textContent).toMatch(/Exit ausstehend/);
  });

  it("liest einen laufenden Piloten alle 5 s neu, einen beendeten nicht", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const live = running();
    const fetch = serve(withPilots([live], [live.id]));
    show(<KpiRow />);
    await screen.findByText("Läuft");
    const reads = () =>
      fetch.mock.calls.filter(([u]) =>
        String(u).endsWith("paper-trading/stream-paper-pilot-07"),
      ).length;
    const before = reads();
    await vi.advanceTimersByTimeAsync(5_100);
    await waitFor(() => expect(reads()).toBeGreaterThan(before));
    cleanup();
    const done = serve(withPilots([pilotView()]));
    show(<KpiRow />);
    await screen.findByText("Beendet");
    const once = done.mock.calls.filter(([u]) =>
      String(u).endsWith("paper-trading/stream-paper-pilot-03"),
    ).length;
    await vi.advanceTimersByTimeAsync(20_000);
    expect(
      done.mock.calls.filter(([u]) =>
        String(u).endsWith("paper-trading/stream-paper-pilot-03"),
      ).length,
    ).toBe(once);
  });

  it("zeigt in der Kopfzeile den Laufstatus des Piloten", async () => {
    const live = running();
    serve(withPilots([live], [live.id]));
    show(<TopBar />);
    expect(await screen.findByText("● PILOT LÄUFT")).toBeTruthy();
  });

  it("meldet nach dem Stream-Ende keinen laufenden Piloten mehr", async () => {
    const base = running();
    const ended = running({
      live: { ...base.live!, phase: "ENDED" },
      network: { edges: [], note: "synthetic", active: false },
    });
    serve(withPilots([ended], [ended.id]));
    const { container } = show(
      <>
        <TopBar />
        <AgentNetwork />
      </>,
    );
    expect(
      await screen.findByText("● STREAM BEENDET · AUSWERTUNG FOLGT"),
    ).toBeTruthy();
    expect(container.querySelector(".is-flowing")).toBeNull();
  });
});

describe("Operatives Dashboard: leere und fehlende Daten", () => {
  it("zeigt ohne Pilot einen leeren Zustand statt Zahlen", async () => {
    serve({ "paper-trading": catalogOf([]) });
    const { container } = show(
      <>
        <KpiRow />
        <ActivityFeed />
        <RecentTrades />
      </>,
    );
    await waitFor(() =>
      expect(
        screen.getAllByText("Noch kein Paper-Pilot vorhanden.").length,
      ).toBeGreaterThan(1),
    );
    expect(container.textContent).not.toMatch(/\d+[,.]\d+ SOL/);
  });

  it("zeigt einen API-Fehler offen, ohne Ersatzwerte", async () => {
    serve({}, { "paper-trading": 503 });
    show(<ActivityFeed />);
    expect(
      await screen.findByText(/Paper-Trading-Daten nicht erreichbar/),
    ).toBeTruthy();
  });

  it("wählt den Piloten über ?pilot= und schreibt die Wahl in die URL", async () => {
    nav.query = "pilot=stream-paper-pilot-01";
    const first = pilotView({ id: "stream-paper-pilot-01", number: 1 });
    serve(withPilots([pilotView(), first]));
    const { container } = show(<KpiRow />);
    await waitFor(() =>
      expect(
        container.querySelector('[data-kpi="Runner"]')?.textContent,
      ).toMatch(/PILOT01/),
    );
  });

  it("rendert das Netzwerk ohne Pilotdaten als reine Architektur", () => {
    render(<AgentNetwork />);
    expect(screen.getByText("Architektur · Rollen und Flüsse")).toBeTruthy();
  });
});
