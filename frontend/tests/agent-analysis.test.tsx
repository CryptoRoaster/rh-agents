import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { AgentOverview } from "@/components/console/agent-card";
import type {
  AgentsResponse,
  AnalysisSummary,
  RoleAnalysis,
  RunDetail,
} from "@/lib/agents-api";
import { blockingReasons, replayKind } from "@/lib/agents-api";
import FIXTURE from "./fixtures/agents-api.json";

// SYNTHETIC figures: they exercise the card's rendering of the analytical
// layer, they describe no real run.
const API = FIXTURE as unknown as { registry: AgentsResponse; run: RunDetail };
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

function role(name: string): RoleAnalysis {
  const judging = name !== "SENTINEL" && name !== "LEDGER";
  return {
    assessed: judging ? 30 : 0,
    evaluated: 120,
    status: judging ? { ASSESSED: 30, ABSTAINED: 90 } : { GATE_RECORDED: 120 },
    judgements: judging ? { [`ASSESSED:${name}_JUDGED`]: 30 } : {},
    directions: { NEUTRAL: 30, NONE: 90 },
    abstentions: judging ? { [`${name}_EVIDENCE_MISSING`]: 90 } : {},
    latest_assessed: judging
      ? {
          as_of: "2026-12-14T07:00:00+00:00",
          judgement: `${name}_JUDGED`,
          basis: "PARTIAL",
          evidence_available: ["CURVE_STATE"],
          evidence_missing: ["TRADE_FLOW"],
        }
      : null,
    capabilities: {
      analyses: [judging ? "synthetic analysis" : "hard gates recorded"],
      needs: ["CURVE_STATE"],
      missing_by_design: [],
    },
    judging,
  };
}

function withAnalysis(schedule: boolean): RunDetail {
  const run = structuredClone(API.run);
  const analysis: AnalysisSummary = {
    version: "agent-analysis-v1",
    label: "analytical judgements",
    trade_release: "NOT_GRANTED",
    model: { state: "NOT_RUN", reason: "no local model", model_calls: 0 },
    resources: { provider_calls: 0, model_calls: 0, reserved_credits: 0 },
    roles: Object.fromEntries(TEN.map((name) => [name, role(name)])),
  };
  run.summary = { ...run.summary!, analysis };
  run.manifest.config = {
    ...run.manifest.config,
    analysis: "agent-analysis-v1",
    schedule: schedule
      ? { kind: "EVENTS", digest: "d".repeat(64), cases: 3, decisions: 9 }
      : null,
  };
  return run;
}

function serve(run: RunDetail) {
  const fetch = vi.fn(async (input: string | URL) => {
    const url = String(input);
    if (url === "/api/agents" || url.startsWith("/api/agents?run="))
      return new Response(JSON.stringify(API.registry), { status: 200 });
    if (/^\/api\/agents\/offline\/runs\/[^/]+$/.test(url))
      return new Response(JSON.stringify(run), { status: 200 });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("Analytische Fähigkeit auf den Agentenkarten", () => {
  it("sagt bei Läufen vor Pipeline v5, dass die Analyse-Schicht fehlt", async () => {
    serve(API.run);
    const { container } = render(<AgentOverview />);
    await screen.findByRole("heading", { name: "ATLAS" });
    const overview = container.querySelector("#agents") as HTMLElement;
    expect(overview.textContent).toMatch(/OFFLINE-REPLAY/);
    for (const name of TEN) {
      const card = within(overview)
        .getByRole("heading", { name })
        .closest("article") as HTMLElement;
      expect(card.textContent).toMatch(/Analyse-Schicht: in diesem Lauf nicht/);
    }
  });

  it("zeigt je Rolle Beurteilung, Enthaltung, fehlende Evidenz und nie eine Freigabe", async () => {
    const fetch = serve(withAnalysis(true));
    const { container } = render(<AgentOverview />);
    await screen.findByRole("heading", { name: "VECTOR" });
    const overview = container.querySelector("#agents") as HTMLElement;
    expect(overview.textContent).toMatch(/EVENT-REPLAY/);
    expect(overview.textContent).toMatch(/Modelle: NOT_RUN/);
    expect(overview.textContent).toMatch(/Credits 0/);
    expect(overview.textContent).not.toMatch(/läuft jetzt|LIVE-AKTIV/);
    for (const name of TEN) {
      const card = within(overview)
        .getByRole("heading", { name })
        .closest("article") as HTMLElement;
      const block = card.querySelector(
        "[data-analysis='present']",
      ) as HTMLElement;
      expect(block).not.toBeNull();
      if (name === "SENTINEL" || name === "LEDGER") {
        expect(block.textContent).toMatch(/beurteilt nicht/);
        continue;
      }
      expect(block.textContent).toContain("Analytisch beurteilt (30/120)");
      expect(block.textContent).toMatch(/keine Handelsfreigabe/);
      expect(block.textContent).toContain(`${name}_JUDGED (PARTIAL)`);
      expect(block.textContent).toContain(`${name}_EVIDENCE_MISSING (90)`);
      expect(block.textContent).toContain("TRADE_FLOW");
    }
    for (const [, init] of fetch.mock.calls as unknown as [
      string,
      RequestInit | undefined,
    ][]) {
      expect(init?.method ?? "GET").toBe("GET");
    }
  });

  it("unterscheidet Offline-Replay und Event-Replay und ordnet Enthaltungen", () => {
    expect(replayKind(withAnalysis(false).manifest.config)).toBe(
      "OFFLINE-REPLAY",
    );
    expect(replayKind(withAnalysis(true).manifest.config)).toBe("EVENT-REPLAY");
    expect(
      blockingReasons({ ...role("ORBIT"), abstentions: { B: 2, A: 5 } }, 1),
    ).toEqual([["A", 5]]);
  });
});
