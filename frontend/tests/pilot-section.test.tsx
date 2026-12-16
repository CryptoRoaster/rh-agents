import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render } from "@testing-library/react";
import { PilotSection } from "@/components/console/pilot-section";
import {
  agentsTarget,
  latestVerdicts,
  type PilotDecision,
  type PilotReport,
} from "@/lib/agents-api";

// SYNTHETIC figures: they exercise the rendering, they describe no real run.
function decision(role: string, verdict: string, at: string): PilotDecision {
  return {
    case_id: "c",
    launch_id: "l",
    decision_at: at,
    offset_seconds: 60,
    processed_at: at,
    analysis_latency_seconds: 20,
    agents: { [role]: { verdict } },
    analysis: {},
    disposition: "OBSERVED_NOT_EXECUTABLE",
    primary_reason: null,
    execution: "NOT_FORWARDED",
    trade_release: "NOT_GRANTED",
  };
}

function report(kind: PilotReport["kind"]): PilotReport {
  return {
    state: "FINISHED",
    configured: true,
    kind,
    pilot_id: "fixture-1",
    observer: {
      run_id: "r",
      mode: kind === "SYNTHETIC_FIXTURE" ? "FIXTURE" : "LIVE_OBSERVE",
      final: true,
      stop_reason: "DURATION_REACHED",
      written_at: "2026-12-15T10:00:00+00:00",
      timeline: {},
      ladder: {
        launches: 7,
        stages: { CLAIM_ONLY: 1, RELEASED: 4, STATE_UNKNOWN: 2 },
        reached: { CLAIM_ONLY: 7, PROBE: 6, WATCH: 4, DEEP_FOLLOW: 3 },
        deep_active: 0,
        observed_active: 0,
        transitions: 30,
      },
      ladder_config: { max_concurrent_deep: 10, budget_credits: 2000 },
      paced_credits_now: 2000,
      depth: { followed: 3, following_now: 0, queued: 0, max_queue: 400 },
      helius: {
        reserved_credits: 120,
        attempts: 80,
        run_credit_cap: 2000,
        run_request_cap: 1500,
        rate_window_room: 1900,
      },
      pumpportal: { ws_state: "CLOSED" },
      pilot: { snapshots: 9, ladder_reads: 4 },
      trade_release: "NOT_GRANTED",
    },
    analysis: {
      final: true,
      snapshots_processed: 9,
      cases: 7,
      decisions: 40,
      pending_decisions: 0,
      specialists_recomputed: 150,
      specialists_carried: 90,
      reproduction_mismatches: 0,
      hypotheses: 5,
      latency_seconds: { p50: 25, p90: 40, max: 45 },
      cycle_seconds: { last: 0.1, max: 0.4 },
      process: { cpu_seconds: 3, max_rss_bytes: 200 * 1024 ** 2 },
    },
    integrity: { decisions_chain: "VERIFIED", hypotheses_chain: "VERIFIED" },
    recent_decisions: [
      decision("PULSE", "NOT_TRIGGERED", "2026-12-15T09:59:00+00:00"),
      decision("PULSE", "TRIGGERED", "2026-12-15T09:58:00+00:00"),
    ],
    hypotheses: { registered: 5, by_signal: {}, recent: [], evaluation: null },
    trade_release: "NOT_GRANTED",
  };
}

afterEach(cleanup);

function pilot03(): PilotReport {
  const base = report("SYNTHETIC_FIXTURE");
  const observer = base.observer!;
  return {
    ...base,
    pilot_id: "fixture-pilot03",
    observer: {
      ...observer,
      run_state: "STOPPED",
      pacing: {
        version: "paced-budget-v1",
        pace_credits_per_day: 10400,
        rate_credits_per_hour: 433.333,
        cap_credits: 2000,
        paced_now: 980,
        spent: 955,
        reserved: 0,
        reservations: 0,
        headroom: 25,
        refusals: { FINALITY_DEFERRED: 15 },
      },
      depth: {
        followed: 10,
        following_now: 0,
        queued: 0,
        max_queue: 400,
        report: {
          runner: "depth-runner-v3",
          followed: 10,
          trades_stored: 20,
          trade_decode: { TRADES: 20 },
          windows: { COMPLETE: 1, INCOMPLETE: 15 },
          tasks: {
            EARLY_OBSERVATION: { WINDOW_CLOSED: 10 },
            TRADE_ACTIVITY: { DONE: 1, PARTIAL: 15 },
          },
          requests: { getTransaction: 39 },
        },
      },
    },
    analysis: {
      ...base.analysis!,
      latency_components_seconds: {
        settle: { p50: 10, p90: 10, max: 10, n: 40 },
        cadence: { p50: 6.7, p90: 13.2, max: 15, n: 40 },
      },
    },
    recent_decisions: [
      {
        ...decision("ATLAS", "INSUFFICIENT_DATA", "2026-12-15T09:59:00+00:00"),
        agents: {
          ATLAS: {
            verdict: "INSUFFICIENT_DATA",
            data_gaps: ["HOLDERS_NOT_READ_YET", "MINT_READ_STALE"],
          },
          VECTOR: {
            verdict: "INSUFFICIENT_DATA",
            data_gaps: ["HOLDERS_NOT_READ_YET"],
          },
        },
      },
    ],
  };
}

describe("PilotSection", () => {
  it("shows a paced pilot's budget, trade flow, task states and missing evidence", () => {
    const view = render(<PilotSection pilot={pilot03()} />);
    const text = view.container.textContent ?? "";
    expect(text).toContain("SYNTHETISCH");
    expect(text).not.toContain("LIVE-BEOBACHTUNG");
    expect(text).toContain("Lauf gestoppt");
    expect(view.getByTestId("pilot-pacing").textContent).toContain(
      "10400 Credits/24 h (433/h)",
    );
    expect(view.getByTestId("pilot-trades").textContent).toContain("20");
    expect(
      view.container.querySelector('[data-need="EARLY_OBSERVATION"]')
        ?.textContent,
    ).toContain("10 Fenster geschlossen");
    const gaps = view.getByTestId("pilot-gaps").textContent ?? "";
    expect(gaps.indexOf("HOLDERS_NOT_READ_YET")).toBeLessThan(
      gaps.indexOf("MINT_READ_STALE"),
    );
    expect(text).toContain("nie „null");
    expect(
      view.container.querySelector('[data-latency-part="cadence"]')
        ?.textContent,
    ).toContain("6.7 s");
  });

  it("splits a v4 run's trades by creator and market and shows the transaction versions", () => {
    const pilot = pilot03();
    pilot.observer!.depth!.report = {
      ...pilot.observer!.depth!.report!,
      runner: "depth-runner-v4",
      trade_decode: {
        TRADES: 14,
        TX_VERSION_0: 5,
        TX_VERSION_1: 7,
        TX_VERSION_LEGACY: 2,
        REFUSED_VERSION_2: 1,
      },
      trade_mix: {
        "MAYHEM:MARKET_SELL": 1,
        "STANDARD:CREATOR_FIRST_BUY": 3,
        "STANDARD:CREATOR_SELL": 2,
        "STANDARD:MARKET_BUY": 6,
        "STANDARD:MARKET_SELL": 2,
      },
    };
    const view = render(<PilotSection pilot={pilot} />);
    const mix = view.getByTestId("pilot-trade-mix").textContent ?? "";
    expect(mix).toContain("Creator-Erstkauf3");
    expect(mix).toContain("Spätere Creator-Trades2 (0 Käufe, 2 Verkäufe)");
    expect(mix).toContain("Markt-Käufe / -Verkäufe6 / 3");
    expect(mix).toContain("v0: 5, v1: 7, legacy: 2");
    expect(mix).toContain("verweigert: v2: 1");
  });

  it("shows no trade split for a runner that does not report one", () => {
    const view = render(<PilotSection pilot={pilot03()} />);
    expect(view.queryByTestId("pilot-trade-mix")).toBeNull();
  });

  it("says a run without a depth report reported no trades, never zero", () => {
    const view = render(<PilotSection pilot={report("LIVE_OBSERVATION")} />);
    expect(view.container.textContent).toContain(
      "Keine Trade-Erfassung in diesem Lauf berichtet.",
    );
    expect(view.queryByTestId("pilot-pacing")).toBeNull();
  });

  it("says plainly that no pilot ran and shows nothing live", () => {
    const view = render(
      <PilotSection
        pilot={{
          state: "NONE",
          configured: false,
          trade_release: "NOT_GRANTED",
        }}
      />,
    );
    expect(view.container.textContent).toContain("Kein Pilotbetrieb");
    expect(view.container.textContent).not.toContain("LIVE-BEOBACHTUNG");
  });

  it("labels a fixture run as synthetic, never as live", () => {
    const view = render(<PilotSection pilot={report("SYNTHETIC_FIXTURE")} />);
    const text = view.container.textContent ?? "";
    expect(text).toContain("SYNTHETISCH");
    expect(text).not.toContain("LIVE-BEOBACHTUNG");
    expect(text).toContain("keine Handelsfreigabe");
    expect(text).toContain("nie inaktiv, unauffällig oder");
  });

  it("shows a live run's stages, budget and the newest verdict per agent", () => {
    const view = render(<PilotSection pilot={report("LIVE_OBSERVATION")} />);
    const text = view.container.textContent ?? "";
    expect(text).toContain("LIVE-BEOBACHTUNG");
    expect(text).toContain("120 / 2000");
    expect(
      view.container.querySelector('[data-stage="DEEP_FOLLOW"]')?.textContent,
    ).toContain("3");
    expect(text).toContain("NOT_TRIGGERED");
  });

  it("says so when a finished pilot had nothing to evaluate", () => {
    const base = report("LIVE_OBSERVATION");
    const pilot: PilotReport = {
      ...base,
      hypotheses: {
        registered: 0,
        by_signal: {},
        recent: [],
        evaluation: { evaluated: {}, missing_outcomes: {} },
      },
    };
    const text = render(<PilotSection pilot={pilot} />).container.textContent;
    expect(text).toContain(
      "Ausgewertet: keine Hypothese (nichts zu bewerten).",
    );
    expect(text).not.toContain("Ausgewertet: .");
  });

  it("shows the data connection and keeps earlier pilots in the history", () => {
    const base = report("LIVE_OBSERVATION");
    const pilot: PilotReport = {
      ...base,
      pilot_id: "pilot02",
      observer: {
        ...base.observer!,
        pumpportal: {
          ws_state: "SUBSCRIBED",
          stream_started_at: "2026-12-15T10:00:30+00:00",
          failed_starts: 0,
          start_attempts: 3,
          last_frame_at: "2026-12-15T10:05:00+00:00",
          guard: {
            ws_messages: 42,
            ws_bytes: 9000,
            ws_connections: 1,
            reconnects: 0,
          },
        },
      },
      history: [
        {
          pilot_id: "pilot02",
          kind: "LIVE_OBSERVATION",
          final: false,
          launches: 7,
        },
        {
          pilot_id: "pilot01",
          kind: "LIVE_OBSERVATION",
          final: true,
          stop_reason: "BUDGET_EXHAUSTED:RECONNECTS_EXHAUSTED",
          launches: 0,
          ws_messages: 0,
          helius_reserved_credits: 0,
          decisions: 0,
        },
      ],
    };
    const view = render(<PilotSection pilot={pilot} />);
    const stream = view.getByTestId("pilot-stream").textContent ?? "";
    expect(stream).toContain("SUBSCRIBED");
    expect(stream).toContain("0 / 3");
    expect(stream).toContain("42 / 1");
    const history = view.getByTestId("pilot-history");
    // Scrolls on its own on a narrow screen instead of widening the section.
    expect(history.parentElement?.className).toBe("table-scroll");
    expect(
      history.querySelector('[data-pilot="pilot01"]')?.textContent,
    ).toContain("BUDGET_EXHAUSTED:RECONNECTS_EXHAUSTED");
    expect(
      history.querySelector('[data-pilot="pilot02"]')?.textContent,
    ).toContain("läuft / offen");
  });

  it("lets every pilot table scroll on its own", () => {
    const view = render(<PilotSection pilot={report("LIVE_OBSERVATION")} />);
    const tables = view.container.querySelectorAll("#continuous-pilot table");
    expect(tables.length).toBeGreaterThan(0);
    tables.forEach((table) =>
      expect(table.parentElement?.className).toBe("table-scroll"),
    );
  });

  it("says plainly when the stream has not delivered an event yet", () => {
    const view = render(<PilotSection pilot={report("LIVE_OBSERVATION")} />);
    expect(view.getByTestId("pilot-stream").textContent).toContain(
      "noch keines",
    );
    expect(view.queryByTestId("pilot-history")).toBeNull();
  });

  it("never shows a pilot of unknown origin as live", () => {
    const view = render(<PilotSection pilot={report("UNKNOWN")} />);
    const text = view.container.textContent ?? "";
    expect(text).toContain("HERKUNFT UNBEKANNT");
    expect(text).not.toContain("LIVE-BEOBACHTUNG");
  });

  it("shows an unreachable pilot as such", () => {
    const view = render(<PilotSection pilot={null} />);
    expect(view.container.textContent).toContain("nicht erreichbar");
  });
});

describe("pilot helpers", () => {
  it("keeps the newest verdict per role", () => {
    const rows = latestVerdicts([
      decision("PULSE", "NOT_TRIGGERED", "2026-12-15T09:59:00+00:00"),
      decision("PULSE", "TRIGGERED", "2026-12-15T09:58:00+00:00"),
    ]);
    expect(rows).toEqual([
      {
        role: "PULSE",
        verdict: "NOT_TRIGGERED",
        at: "2026-12-15T09:59:00+00:00",
      },
    ]);
  });

  it("proxies only the pilot path, GET-only by construction", () => {
    expect(agentsTarget(["pilot"], new URLSearchParams())?.pathname).toBe(
      "/api/agents/pilot",
    );
    expect(agentsTarget(["pilot", "stop"], new URLSearchParams())).toBeNull();
  });
});
