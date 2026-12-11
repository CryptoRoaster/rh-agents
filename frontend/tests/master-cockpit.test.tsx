import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { Sidebar } from "@/components/console/sidebar";
import { AgentOverview } from "@/components/console/agent-card";
import { AgentNetwork } from "@/components/console/agent-network";
import { AgentStatusPage } from "@/components/console/agent-status";
import { SolanaPanel } from "@/components/console/solana-panel";
import { consoleAgents } from "@/lib/console-data";
import { AGENT_STATUS, STAGE_LABEL } from "@/lib/agent-status";

const TEN = [
  "COMMANDER",
  "SENTINEL",
  "ORBIT",
  "VECTOR",
  "PULSE",
  "SIGNAL",
  "ATLAS",
  "ANCHOR",
  "FUSE",
  "LEDGER",
];

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("Hauptnavigation", () => {
  it("erreicht alle bisherigen Bereiche und die neuen Seiten", () => {
    render(<Sidebar current="solana" />);
    const nav = screen.getByRole("navigation", { name: "Hauptnavigation" });
    const links = within(nav).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/#dashboard",
      "/scout",
      "/solana",
      "/agents",
      "/#trades",
      "/#analytics",
      "/#positions",
      "/#controls",
      "/#activity",
      "/#controls",
    ]);
    const current = links.filter((link) => link.getAttribute("aria-current"));
    expect(current.map((link) => link.textContent)).toEqual(["Solana"]);
    expect(
      screen.getByRole("link", { name: "RH Agents Dashboard" }),
    ).toHaveProperty("pathname", "/");
  });

  it("verlinkt auf dem Dashboard die Abschnitte als Anker", () => {
    render(<Sidebar />);
    const nav = screen.getByRole("navigation", { name: "Hauptnavigation" });
    const hrefs = within(nav)
      .getAllByRole("link")
      .map((link) => link.getAttribute("href"));
    expect(hrefs[0]).toBe("#dashboard");
    expect(hrefs).toContain("/agents");
    expect(hrefs).toContain("#trades");
  });
});

describe("Die zehn Agents", () => {
  it("behält alle zehn Rollen in Daten, Status und Netzwerk", () => {
    expect(consoleAgents.map((agent) => agent.name).sort()).toEqual(
      [...TEN].sort(),
    );
    expect(AGENT_STATUS.map((item) => item.name).sort()).toEqual(
      [...TEN].sort(),
    );
    render(<AgentNetwork />);
    const diagram = screen.getByRole("img");
    for (const name of TEN)
      expect(within(diagram).getByText(name)).toBeTruthy();
  });

  it("zeigt im Agent Overview den belegten Entwicklungsstand neben klar markierten Demowerten", () => {
    const { container } = render(<AgentOverview />);
    const overview = container.querySelector("#agents") as HTMLElement;
    expect(overview.dataset.source).toBe("demo");
    expect(within(overview).getByText("DEMO")).toBeTruthy();
    expect(overview.textContent).toMatch(/kein Agent läuft/);
    for (const status of AGENT_STATUS) {
      const card = within(overview)
        .getByRole("heading", { name: status.name })
        .closest("article") as HTMLElement;
      expect(card.textContent).toContain(STAGE_LABEL[status.stage]);
      // Every number on a card is named a demo value.
      expect(card.textContent).toMatch(/Demo-(Konfidenz|Gesundheit)/);
      expect(card.textContent).not.toMatch(/Planned specialist|Paper service/);
      expect(
        within(card)
          .getByRole("link", { name: /Entwicklungsstand/ })
          .getAttribute("href"),
      ).toBe(`/agents#${status.name.toLowerCase()}`);
    }
  });

  it("stuft nur SENTINEL und LEDGER als laufende Dienste ein und keinen Agent als autonom aktiv", () => {
    const services = AGENT_STATUS.filter((item) => item.stage === "SERVICE");
    expect(services.map((item) => item.name).sort()).toEqual([
      "LEDGER",
      "SENTINEL",
    ]);
    for (const item of AGENT_STATUS) {
      expect(item.built.length).toBeGreaterThan(0);
      expect(item.missing.length).toBeGreaterThan(0);
      for (const flag of item.operation.flags.filter((f) => f.includes("=")))
        expect(flag).toMatch(/=(false|disabled)$/);
    }
  });
});

describe("Agenten-Seite", () => {
  it("zeigt je Agent Zuständigkeit, Fähigkeiten, Evidenz, Betrieb und Lücken ohne erfundene Kennzahlen", () => {
    const { container } = render(<AgentStatusPage />);
    expect(
      screen.getByRole("heading", {
        level: 1,
        name: "Agenten und Entwicklungsstand",
      }),
    ).toBeTruthy();
    expect(container.textContent).toMatch(/keine Live-Aktivität/);
    expect(
      screen.getByRole("navigation", { name: "Hauptnavigation" }),
    ).toBeTruthy();
    for (const name of TEN) {
      const section = container.querySelector(
        `#${name.toLowerCase()}`,
      ) as HTMLElement;
      expect(section).toBeTruthy();
      for (const heading of [
        "Implementiert",
        "Evidenz und Daten",
        "Schnittstellen",
        "Betrieb",
        "Fehlt noch",
        "Bezug zu Solana Intelligence",
      ])
        expect(
          within(section).getByRole("heading", { name: heading }),
        ).toBeTruthy();
      // No confidence, health, win rate or activity figure on the status page
      // (a documented policy limit such as SENTINEL's 35 % stays allowed).
      expect(section.textContent).not.toMatch(
        /confidence|Konfidenz|Gesundheit|Trefferquote|verarbeitet|Letzte (Demo-)?Aktion/i,
      );
    }
    const summary = screen.getByRole("region", { name: "Zusammenfassung" });
    expect(summary.textContent).toMatch(/Autonom aktiv0/);
  });

  it("ordnet Solana nur dort zu, wo die Dokumentation es belegt", () => {
    const related = AGENT_STATUS.filter((item) => item.solana.length > 0);
    expect(related.map((item) => item.name).sort()).toEqual([
      "ATLAS",
      "SENTINEL",
    ]);
    const { container } = render(<AgentStatusPage />);
    const atlas = container.querySelector("#atlas") as HTMLElement;
    expect(atlas.textContent).toMatch(/nicht an ATLAS angebunden/);
    expect(
      within(atlas)
        .getAllByRole("link")
        .map((link) => link.getAttribute("href")),
    ).toEqual(["/solana/wallets", "/solana/system"]);
    const orbit = container.querySelector("#orbit") as HTMLElement;
    expect(orbit.textContent).toMatch(/Keine dokumentierte Zuordnung/);
  });
});

// Labelled UI fixture: a synthetic recorded run, not operational data.
const OVERVIEW = {
  now: "2026-01-02T00:00:00+00:00",
  selection: {
    scope: "RUN",
    run_id: "00000000-0000-4000-8000-000000000001",
    label: "SYNTH-RUN",
    mixed: false,
    note: null,
  },
  observation: {
    latest_run: {
      run_id: "00000000-0000-4000-8000-000000000001",
      label: "SYNTH-RUN",
      approval_key: null,
      mode: "LIVE_OBSERVE",
      is_fixture: false,
      started_at: "2026-01-01T10:00:00+00:00",
      scope_start: "2026-01-01T10:00:00+00:00",
      stopped_at: "2026-01-01T11:00:00+00:00",
      stop_reason: "DURATION_REACHED",
      duration_seconds: 3600,
      finished: true,
    },
    running: false,
    runs: 1,
    active_processes: "none",
  },
  discovery: {
    launches: 42,
    phases: {},
    modes: {},
    mode_basis: "MIXED",
    migrations_matched: 0,
    migrations_unmatched: 0,
  },
  coverage: {
    dq_records: [],
    value_classes: { MEASURED: 10, PENDING: 30 },
    creation_time_unknown: 0,
    holders_read: 0,
  },
  anomalies: {
    launches_review: 2,
    launches_watch: 5,
    by_code: {},
    top_review: [],
    note: "",
  },
  budget: [
    {
      run: "SYNTH-RUN",
      approval_credits_limit: 900,
      credits_reserved: 77,
      credits_billed: 70,
      billed_basis: "PROVIDER_CONFIRMED",
    },
  ],
};

describe("Solana Intelligence im Dashboard", () => {
  it("zeigt den aufgezeichneten Lauf als echte Daten und verlinkt alle sechs Bereiche", async () => {
    const fetch = vi.fn(
      async () => new Response(JSON.stringify(OVERVIEW), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetch);
    const { container } = render(<SolanaPanel />);
    await screen.findByText("42");
    const panel = container.querySelector("#solana") as HTMLElement;
    expect(panel.dataset.source).toBe("recorded");
    expect(panel.textContent).toMatch(/ECHTE DATEN/);
    expect(panel.textContent).toMatch(/Kein Lauf aktiv\./);
    expect(panel.textContent).not.toMatch(/Live-Beobachtung läuft/);
    expect(panel.textContent).toMatch(/10 \/ 40/);
    expect(panel.textContent).toMatch(/70 \/ 900 genehmigt/);
    expect(panel.textContent).toMatch(/kein Betrugsurteil/);
    const nav = within(panel).getByRole("navigation", {
      name: "Solana-Bereiche",
    });
    expect(
      within(nav)
        .getAllByRole("link")
        .map((link) => link.getAttribute("href")),
    ).toEqual([
      "/solana",
      "/solana/token",
      "/solana/wallets",
      "/solana/rug",
      "/solana/monitoring",
      "/solana/system",
    ]);
    for (const [input, init] of fetch.mock.calls as unknown as [
      string,
      RequestInit | undefined,
    ][]) {
      expect(String(input)).toBe("/api/solana/overview");
      expect(init?.method ?? "GET").toBe("GET");
    }
  });

  it("zeigt bei nicht erreichbarer Schnittstelle den Fehler statt Zahlen", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 503 })),
    );
    const { container } = render(<SolanaPanel />);
    await screen.findByText(/Solana-Schnittstelle nicht erreichbar/);
    const panel = container.querySelector("#solana") as HTMLElement;
    expect(panel.querySelector("dl")).toBeNull();
    expect(panel.textContent).toMatch(/keine Ersatzwerte/);
  });
});
