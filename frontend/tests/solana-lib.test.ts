import { describe, expect, it } from "vitest";
import {
  analysisRunCounts,
  budgetsByProvider,
  completenessLabel,
  originLabel,
  originTone,
  type Period,
  formatAge,
  formatRatio,
  formatSol,
  launchesPath,
  modeLabel,
  modeTone,
  radarGeometry,
  solanaTarget,
  usage,
  type LaunchScore,
} from "@/lib/solana";

const BASE = "http://127.0.0.1:8100";
const ID = "0f6b1e2a-3c4d-4e5f-8a9b-0c1d2e3f4a5b";

describe("solana proxy boundary", () => {
  it("allows only the three read-only paths", () => {
    expect(solanaTarget(["status"], new URLSearchParams(), BASE)?.href).toBe(
      `${BASE}/api/solana/status`,
    );
    expect(
      solanaTarget(["launches", ID], new URLSearchParams(), BASE),
    ).not.toBeNull();
    for (const path of [
      ["trade"],
      ["launches", "not-a-uuid"],
      ["..", "api", "orders"],
      ["status", "x"],
      ["paper", "buy"],
    ])
      expect(solanaTarget(path, new URLSearchParams(), BASE)).toBeNull();
  });

  it("forwards only validated query values", () => {
    const url = solanaTarget(
      ["launches"],
      new URLSearchParams(
        "sort=score&phase=MIGRATED&quality=LOW&limit=50&offset=0&evil=1&sort2=x",
      ),
      BASE,
    );
    expect(Object.fromEntries(url!.searchParams)).toEqual({
      sort: "score",
      phase: "MIGRATED",
      quality: "LOW",
      limit: "50",
      offset: "0",
    });
    const bad = solanaTarget(
      ["launches"],
      new URLSearchParams("sort=price&phase=RUG&limit=99999"),
      BASE,
    );
    expect([...bad!.searchParams]).toEqual([]);
  });

  it("refuses base URLs with credentials or foreign schemes", () => {
    expect(
      solanaTarget(
        ["status"],
        new URLSearchParams(),
        "http://u:p@127.0.0.1:8100",
      ),
    ).toBeNull();
    expect(
      solanaTarget(["status"], new URLSearchParams(), "file:///etc"),
    ).toBeNull();
  });

  it("builds the list path from sort and filters", () => {
    expect(launchesPath("age", null, null)).toBe("launches?sort=age&limit=200");
    expect(launchesPath("score", "BONDING_CURVE", "HIGH")).toBe(
      "launches?sort=score&limit=200&phase=BONDING_CURVE&quality=HIGH",
    );
  });
});

describe("presentation helpers never invent values", () => {
  it("labels the data mode", () => {
    expect(modeLabel("LIVE_OBSERVE")).toBe("LIVE OBSERVE");
    expect(modeTone("FIXTURE")).toBe("purple");
    expect(modeTone("DISCONNECTED")).toBe("red");
  });

  it("shows UNKNOWN for missing numbers, not zero", () => {
    expect(formatSol(null)).toBe("UNKNOWN");
    expect(formatSol("12.5")).toBe("12.5 SOL");
    expect(formatRatio(undefined)).toBe("UNKNOWN");
    expect(formatRatio("0.105")).toBe("+10.5%");
    expect(formatRatio("-0.2")).toBe("-20.0%");
    expect(formatAge(null)).toBe("UNKNOWN");
    expect(formatAge(75)).toBe("1m 15s");
    expect(usage(null, 300)).toEqual({ label: "UNKNOWN", share: null });
    expect(usage(150, 300).share).toBe(0.5);
  });

  it("draws no radar point for an UNKNOWN dimension", () => {
    const score = {
      dimensions: [
        { dimension: "GAP", band: "HIGH", points: 100 },
        { dimension: "LIQUIDITY", band: null, points: null },
        { dimension: "SPEED", band: "LOW", points: 0 },
      ],
    } as unknown as LaunchScore;
    const { axes, points } = radarGeometry(score, 50);
    expect(axes.map((a) => a.known)).toEqual([true, false, true, false, false]);
    expect(points.map((p) => p.dimension)).toEqual(["GAP", "SPEED"]);
    expect(points[0].y).toBeCloseTo(-50);
    expect(points[1].x).toBeCloseTo(0);
  });
});

describe("cost-optimised discovery helpers", () => {
  it("names every data origin and never shows fixtures as live", () => {
    expect(originLabel("FIXTURE")).toBe("FIXTURE DATA");
    expect(originLabel("LIVE")).toBe("LIVE DATA");
    expect(originLabel("OFFLINE_REPLAY")).toBe("OFFLINE REPLAY");
    expect(originLabel("MIXED")).toBe("MIXED ORIGINS");
    expect(originLabel(undefined)).toBe("NO DATA");
    expect(originTone("FIXTURE")).not.toBe(originTone("LIVE"));
  });

  it("keeps the newest row per provider and period", () => {
    const row = (provider: string, period: Period, start: string) => ({
      provider,
      period,
      period_start: start,
      credits_used: 1,
      credits_limit: 10,
      requests: 0,
      requests_limit: null,
      http_attempts: 0,
      ws_messages: 0,
      ws_messages_limit: null,
      ws_bytes: 0,
      ws_bytes_limit: null,
      reconnects: 0,
      reconnects_limit: null,
      by_method: {},
      exhausted: null,
      updated_at: null,
    });
    const grouped = budgetsByProvider([
      row("HELIUS_FREE", "DAY", "2026-12-05"),
      row("HELIUS_FREE", "DAY", "2026-12-06"),
      row("PUMPPORTAL_FREE", "MONTH", "2026-12"),
    ]);
    expect(grouped.HELIUS_FREE.DAY?.period_start).toBe("2026-12-06");
    expect(grouped.PUMPPORTAL_FREE.MONTH?.period_start).toBe("2026-12");
    expect(grouped.HELIUS_FREE.MONTH).toBeUndefined();
  });

  it("shows 5D completeness as known/of, UNKNOWN when absent", () => {
    expect(completenessLabel(undefined)).toBe("UNKNOWN");
    expect(
      completenessLabel({
        known: ["GAP"],
        unknown: ["LIQUIDITY", "SPEED", "WHALES", "PULSE"],
        known_count: 1,
        of: 5,
        complete: false,
      }),
    ).toBe("1/5");
  });
});

describe("analysis run counts", () => {
  it("separates attempts from analyses and marks recounted summaries", () => {
    expect(
      analysisRunCounts({
        summary_version: 3,
        planned: 25,
        attempted: 5,
        analysed: 0,
        partially_analysed: 5,
        not_reached: 21,
      }),
    ).toBe(
      "planned 25 · attempted 5 · analysed 0 · partially 5 · not reached 21",
    );
    // LIVE02's stored version 2 summary, as the API shows it recounted.
    expect(
      analysisRunCounts({
        summary_version: 2,
        recounted_from: 2,
        planned: 25,
        attempted: 5,
        analysed: 0,
        partially_analysed: 5,
        not_reached: 21,
      }),
    ).toBe(
      "planned 25 · attempted 5 · analysed 0 · partially 5 · not reached 21 (summary v2, recounted)",
    );
    expect(analysisRunCounts({ planned: 25, attempted: 1, analysed: 0 })).toBe(
      "planned 25 · attempted 1 · analysed 0 (legacy summary)",
    );
    expect(
      analysisRunCounts({
        summary_version: 3,
        planned: Number.NaN,
        attempted: undefined,
        analysed: 2.7,
      }),
    ).toBe("planned ? · attempted ? · analysed 2");
  });
});
