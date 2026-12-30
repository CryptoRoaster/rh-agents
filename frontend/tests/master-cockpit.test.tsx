import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { Sidebar } from "@/components/console/sidebar";
import { AgentOverview } from "@/components/console/agent-card";
import { AgentNetwork } from "@/components/console/agent-network";
import { AgentStatusPage } from "@/components/console/agent-status";

const nav = vi.hoisted(() => ({ query: "", replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  usePathname: () => "/agents",
  useRouter: () => ({ replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));
import { SolanaPanel } from "@/components/console/solana-panel";
import { consoleAgents } from "@/lib/console-data";
import type {
  AgentsResponse,
  CasesResponse,
  DecisionEntry,
  RunDetail,
} from "@/lib/agents-api";
import FIXTURE from "./fixtures/agents-api.json";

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
      "/solana/intelligence",
      "/solana/paper-trading",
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

// Labelled UI fixture: produced by the backend agents API from the synthetic
// test bundle (see its _label); not operational data.
const API = FIXTURE as unknown as {
  registry: AgentsResponse;
  run: RunDetail;
  cases: CasesResponse;
  decision: DecisionEntry;
};

function serveAgents(
  registry: AgentsResponse = API.registry,
  run: RunDetail = API.run,
) {
  const fetch = vi.fn(async (input: string | URL) => {
    const url = String(input);
    let body: unknown = null;
    if (url === "/api/agents" || url.startsWith("/api/agents?run="))
      body = registry;
    else if (/^\/api\/agents\/offline\/runs\/[^/]+$/.test(url)) body = run;
    else if (url.includes("/cases")) body = API.cases;
    else if (url.includes("/decisions/")) body = API.decision;
    return body === null
      ? new Response("{}", { status: 404 })
      : new Response(JSON.stringify(body), { status: 200 });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("Die zehn Agents", () => {
  it("behält alle zehn Rollen in Daten, Registry und Netzwerk", () => {
    expect(consoleAgents.map((agent) => agent.name).sort()).toEqual(
      [...TEN].sort(),
    );
    expect(API.registry.agents.map((item) => item.name).sort()).toEqual(
      [...TEN].sort(),
    );
    render(<AgentNetwork />);
    const diagram = screen.getByRole("img");
    for (const name of TEN)
      expect(within(diagram).getByText(name)).toBeTruthy();
  });

  it("zeigt im Agent Overview Offline-Befunde aus der Backend-Registry statt Demowerten", async () => {
    const fetch = serveAgents();
    const { container } = render(<AgentOverview />);
    await screen.findByRole("heading", { name: "ATLAS" });
    const overview = container.querySelector("#agents") as HTMLElement;
    expect(overview.dataset.source).toBe("offline");
    expect(overview.textContent).toMatch(/OFFLINE-REPLAY/);
    expect(overview.textContent).toMatch(/keine Live-Aktivität/);
    expect(overview.textContent).not.toMatch(/DEMO|Demo-/);
    for (const name of TEN) {
      const card = within(overview)
        .getByRole("heading", { name })
        .closest("article") as HTMLElement;
      expect(card.textContent).toMatch(/Offline auf echten Daten geprüft/);
      expect(
        within(card)
          .getByRole("link", { name: /Fähigkeiten und Evidenz/ })
          .getAttribute("href"),
      ).toBe(`/agents#${name.toLowerCase()}`);
    }
    const atlas = within(overview)
      .getByRole("heading", { name: "ATLAS" })
      .closest("article") as HTMLElement;
    const usable = API.run.summary!.agent_usable!.ATLAS;
    const evaluated = API.run.summary!.agent_evaluated!.ATLAS;
    expect(atlas.textContent).toContain(`Fälle bewertet${evaluated}`);
    expect(atlas.textContent).toContain(`Verwertbar ${usable}`);
    for (const [input, init] of fetch.mock.calls as unknown as [
      string,
      RequestInit | undefined,
    ][]) {
      expect(String(input)).toMatch(/^\/api\/agents/);
      expect(init?.method ?? "GET").toBe("GET");
    }
  });

  it("zeigt ohne verifizierten Lauf keine Ersatzzahlen", async () => {
    const registry = structuredClone(API.registry);
    registry.offline_evidence.reference_run = null;
    for (const item of registry.agents)
      item.state.offline_validation = {
        state: "NOT_VALIDATED",
        basis: "Kein verifizierter Offline-Lauf vorhanden.",
      };
    serveAgents(registry);
    const { container } = render(<AgentOverview />);
    await screen.findByRole("heading", { name: "ATLAS" });
    const overview = container.querySelector("#agents") as HTMLElement;
    expect(overview.querySelectorAll(".agent-meter")).toHaveLength(0);
    expect(overview.textContent).toMatch(/Nicht offline geprüft/);
    expect(overview.textContent).toMatch(/keine Ersatzwerte/);
  });

  it("zeigt bei nicht erreichbarer Registry den Fehler und keine Karten", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 502 })),
    );
    const { container } = render(<AgentOverview />);
    await screen.findByText(/Agenten-Registry nicht erreichbar/);
    expect(container.querySelectorAll("article")).toHaveLength(0);
  });

  it("führt keinen Agent als laufend oder aktiviert", () => {
    for (const item of API.registry.agents) {
      expect(item.state.runtime.state).toBe("NO_RUNTIME_EVIDENCE");
      expect(item.state.activation.state).toBe("DISABLED_BY_DEFAULT");
      expect(item.capabilities.length).toBeGreaterThan(0);
      expect(item.gaps.length).toBeGreaterThan(0);
      for (const flag of item.operation.flags.filter((f) => f.includes("=")))
        expect(flag).toMatch(/=(false|disabled)$/);
    }
    expect(API.registry.live_activity.state).toBe("NONE");
    expect(API.run.manifest.execution.forwarded).toBe(0);
    expect(API.run.manifest.models.external_calls).toBe(0);
  });
});

describe("Agenten-Seite", () => {
  it("zeigt je Agent Fähigkeiten, Evidenz, Betrieb und Lücken ohne erfundene Kennzahlen", async () => {
    serveAgents();
    const { container } = render(<AgentStatusPage />);
    expect(
      screen.getByRole("heading", {
        level: 1,
        name: "Agenten und Entwicklungsstand",
      }),
    ).toBeTruthy();
    await screen.findByRole("heading", {
      name: "Offline-Entscheidungsprozess",
    });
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
        "Fähigkeiten",
        "Evidenz und Abhängigkeiten",
        "Schnittstellen",
        "Betrieb",
        "Fehlt noch",
        "Offline-Evidenz",
        "Bezug zu Solana Intelligence",
      ])
        expect(
          within(section).getByRole("heading", { name: heading }),
        ).toBeTruthy();
      expect(section.textContent).toMatch(/keine Laufzeit-Evidenz/);
      expect(section.textContent).not.toMatch(
        /confidence|Konfidenz|Gesundheit|Trefferquote|Rendite|Gewinn|Letzte (Demo-)?Aktion/i,
      );
    }
    const summary = screen.getByRole("region", { name: "Zusammenfassung" });
    expect(summary.textContent).toMatch(/Autonom aktiv0/);
    expect(summary.textContent).toMatch(/EARLY/);
  });

  it("zeigt den Offline-Prozess mit Entscheidungen, Gründen und Protokoll je Fall", async () => {
    serveAgents();
    const { container } = render(<AgentStatusPage />);
    await screen.findByRole("heading", {
      name: "Offline-Entscheidungsprozess",
    });
    const offline = container.querySelector("#offline") as HTMLElement;
    expect(offline.textContent).toMatch(/Hash-Kette verifiziert/);
    expect(offline.textContent).toMatch(/An Ausführung weitergegeben0/);
    expect(offline.textContent).toMatch(/gesperrt \/ 0/);
    const stages = within(offline).getByRole("list", { name: "Ablauf" });
    expect(
      within(stages)
        .getAllByRole("listitem")
        .map((item) => item.querySelector("strong")?.textContent),
    ).toEqual([
      "Aufnahme",
      "Spezialisten",
      "Workflow",
      "FUSE",
      "COMMANDER",
      "SENTINEL",
      "LEDGER",
    ]);
    const table = within(offline).getByRole("table", {
      name: "Entscheidungen je Zeitpunkt",
    });
    expect(table.textContent).toMatch(/\+60 s/);
    expect(table.textContent).toMatch(/Blockiert: Evidenz unzureichend/);
    const cases = await within(offline).findByRole("table", { name: "Fälle" });
    expect(within(cases).getAllByRole("row")).toHaveLength(
      API.cases.cases.length + 1,
    );
    fireEvent.click(
      within(cases).getAllByRole("button", { name: "Protokoll" })[0],
    );
    const detail = await within(offline).findByLabelText("Protokolleintrag");
    expect(detail.textContent).toMatch(/NOT_FORWARDED/);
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
  it("zeigt den aufgezeichneten Lauf als echte Daten und verlinkt alle sieben Bereiche", async () => {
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
      "/solana/strategy-research",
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

describe("Evidenztiefe im Offline-Bereich", () => {
  it("sagt bei älteren Läufen, dass Evidenztiefe und Trennung fehlen", async () => {
    serveAgents();
    const { container } = render(<AgentStatusPage />);
    await screen.findByRole("heading", {
      name: "Offline-Entscheidungsprozess",
    });
    const offline = container.querySelector("#offline") as HTMLElement;
    expect(offline.textContent).toMatch(
      /nicht erfasst \(Lauf vor Pipeline-Version 2\)/,
    );
    expect(offline.textContent).toMatch(/nicht getrennt/);
  });

  it("zeigt Evidenztiefe, Risikoanfrage und getrennte Qualitäten", async () => {
    // Labelled UI fixture: a synthetic v2 run, not operational data.
    const run = structuredClone(API.run);
    run.summary = {
      ...run.summary!,
      evidence_depth: {
        trade_flow: { NOT_CAPTURED: 2 },
        curve_points: { "1": 1, "3": 1 },
      },
      risk_request_missing: { holder_metrics: 2, fees: 2 },
      risk_request_completeness: { "0.5833": 2 },
      consistency_conflicts: {},
      consistency_agreements: { ORBIT_ATLAS_BOTH_CAUTIOUS: 1 },
    };
    run.evaluation!.evaluation_version = 2;
    run.evaluation!.rows = run.evaluation!.rows.map((row) => ({
      ...row,
      by_quality: {
        COMPARABLE: {
          samples: 3,
          median: "0.10",
          quartiles: null,
          drops_at_or_below_watch: 0,
        },
        UNASSESSED: {
          samples: 1,
          median: "-0.60",
          quartiles: null,
          drops_at_or_below_watch: 1,
        },
      },
    }));
    serveAgents(API.registry, run);
    const { container } = render(<AgentStatusPage />);
    await screen.findByRole("heading", {
      name: "Offline-Entscheidungsprozess",
    });
    const offline = container.querySelector("#offline") as HTMLElement;
    expect(offline.textContent).toMatch(/Evidenztiefe je Entscheidung/);
    expect(offline.textContent).toMatch(/nie\s+ausführbar/);
    expect(offline.textContent).toMatch(/HandelsflussNOT_CAPTURED2/);
    expect(offline.textContent).toMatch(/holder_metrics2/);
    expect(offline.textContent).toMatch(/FUSE: WidersprücheKeine Einträge\./);
    expect(offline.textContent).not.toMatch(/nicht getrennt/);
    expect(offline.textContent).toMatch(/3 \/ 0\.10/);
    expect(offline.textContent).toMatch(/1 \/ -0\.60/);
    // A run before pipeline v4 shows no curve model and no model limits.
    expect(offline.textContent).not.toMatch(/Modellgrenzen/);
  });

  it("zeigt Kurvenmodell, Kurvenvariante, Herkunft und Modellgrenzen", async () => {
    // Labelled UI fixture: a synthetic v4 run, not operational data.
    const run = structuredClone(API.run);
    run.summary = {
      ...run.summary!,
      evidence_depth: { trade_flow: { NOT_CAPTURED: 2 } },
      risk_request_missing: {},
      risk_request_completeness: {},
      consistency_conflicts: { PRICE_ACCELERATING_WITH_OUTFLOW: 1 },
      consistency_agreements: {},
      conflict_origins: { MEASUREMENT: 1 },
      curve_model: { CONSISTENT: 2, CONSISTENT_WITH_RESERVE_ADJUSTMENT: 1 },
      curve_variants: { STANDARD: 2, MAYHEM_MODE: 1 },
    };
    serveAgents(API.registry, run);
    const { container } = render(<AgentStatusPage />);
    await screen.findByRole("heading", {
      name: "Offline-Entscheidungsprozess",
    });
    const offline = container.querySelector("#offline") as HTMLElement;
    expect(offline.textContent).toMatch(/FUSE: Herkunft der Widersprüche/);
    expect(offline.textContent).toMatch(/MEASUREMENT1/);
    expect(offline.textContent).toMatch(/ANCHOR: Kurvenmodell je Entscheidung/);
    expect(offline.textContent).toMatch(/CONSISTENT_WITH_RESERVE_ADJUSTMENT1/);
    expect(offline.textContent).toMatch(/MAYHEM_MODE1/);
    expect(offline.textContent).toMatch(/Modellgrenzen/);
    expect(offline.textContent).toMatch(/vorbereitet, nicht ausgeführt/);
  });
});

describe("Referenzlauf der Agenten", () => {
  const live04 = "20261213T100000Z-STRICT-aaaaaaaa";
  const replay = "20261213T110000Z-STRICT-bbbbbbbb";
  const onchain = "20261213T100005Z-ONCHAIN_RECONSTRUCTED-cccccccc";
  // Labelled UI fixture: synthetic run ids and counts, no real run.
  function choices(): AgentsResponse {
    const registry = structuredClone(API.registry);
    registry.offline_evidence = {
      ...registry.offline_evidence,
      reference_run: live04,
      reference_selected_by: "RULE",
      reference_rule: "newest data first",
      runs: [
        {
          run_id: replay,
          created_at: "2026-12-13T11:00:00+00:00",
          code_version: "1234567890abcdef",
          pipeline: "offline-pipeline-v3",
          knowledge_mode: "STRICT",
          kill_switch: false,
          data: ["LIVE02", "LIVE03"],
          discovery_schema: 3,
          exported_at: "2026-12-11T19:45:00+00:00",
          decisions: 4116,
          verified: true,
          eligible_as_reference: true,
        },
        {
          run_id: live04,
          created_at: "2026-12-13T10:00:00+00:00",
          code_version: "1234567890abcdef",
          pipeline: "offline-pipeline-v3",
          knowledge_mode: "STRICT",
          kill_switch: false,
          data: ["LIVE04"],
          discovery_schema: 4,
          exported_at: "2026-12-13T07:41:00+00:00",
          decisions: 2928,
          verified: true,
          eligible_as_reference: true,
        },
        {
          run_id: onchain,
          created_at: "2026-12-13T10:00:05+00:00",
          code_version: "1234567890abcdef",
          pipeline: "offline-pipeline-v3",
          knowledge_mode: "ONCHAIN_RECONSTRUCTED",
          kill_switch: false,
          data: ["LIVE04"],
          discovery_schema: 4,
          exported_at: "2026-12-13T07:41:00+00:00",
          decisions: 2928,
          verified: true,
          eligible_as_reference: false,
        },
      ],
    };
    return registry;
  }

  afterEach(() => {
    nav.query = "";
    nav.replace.mockReset();
  });

  it("zeigt LIVE04 nach Regel, listet alle Läufe und wählt über die URL", async () => {
    serveAgents(choices());
    render(<AgentStatusPage />);
    const picker = await screen.findByRole("region", { name: "Referenzlauf" });
    const select = within(picker).getByRole("combobox", {
      name: "Offline-Lauf",
    }) as HTMLSelectElement;
    expect(select.value).toBe(live04);
    const options = within(select).getAllByRole("option");
    expect(options.map((item) => item.textContent)).toEqual([
      expect.stringMatching(/^LIVE02 \+ LIVE03 – STRICT – Pipeline v3/),
      expect.stringMatching(
        /^LIVE04 – STRICT – Pipeline v3 – Code 1234567 – 2928/,
      ),
      expect.stringMatching(/^LIVE04 – On-Chain-Rekonstruktion/),
    ]);
    expect(picker.textContent).toMatch(/nach Regel: neueste Daten zuerst/);
    fireEvent.change(select, { target: { value: onchain } });
    expect(nav.replace).toHaveBeenCalledWith(`/agents?run=${onchain}`);
  });

  it("fragt einen in der URL genannten Lauf ausdrücklich an und kennzeichnet Nicht-Referenzen", async () => {
    nav.query = `run=${onchain}`;
    const registry = choices();
    registry.offline_evidence.reference_run = onchain;
    registry.offline_evidence.reference_selected_by = "REQUESTED";
    const fetch = serveAgents(registry);
    render(<AgentStatusPage />);
    const picker = await screen.findByRole("region", { name: "Referenzlauf" });
    expect(fetch.mock.calls.map((call) => String(call[0]))).toContain(
      `/api/agents?run=${onchain}`,
    );
    expect(picker.textContent).toMatch(/hier ausgewählt/);
    expect(picker.textContent).toMatch(/keine Validierungsbasis/);
    fireEvent.click(
      within(picker).getByRole("button", { name: "Regel anwenden" }),
    );
    expect(nav.replace).toHaveBeenCalledWith("/agents");
  });

  it("ignoriert eine ungültige Lauf-Angabe in der URL", async () => {
    nav.query = "run=../../etc";
    const fetch = serveAgents(choices());
    render(<AgentStatusPage />);
    await screen.findByRole("region", { name: "Referenzlauf" });
    expect(fetch.mock.calls.map((call) => String(call[0]))).toContain(
      "/api/agents",
    );
    expect(
      fetch.mock.calls.some((call) => String(call[0]).includes("etc")),
    ).toBe(false);
  });
});
