import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { Storage } from "@/components/solana/ck/market/storage";
import { VIEWS } from "@/components/solana/ck/market/method";
import {
  bytes,
  type StorageGrowth,
  type StorageReport,
  type StorageScenario,
} from "@/lib/market";

// Labelled UI fixture: SYNTHETIC values for component tests only.
type Report = Extract<StorageReport, { available: true }>;

const growth = (
  size: number,
  extra: Partial<StorageGrowth> = {},
): StorageGrowth => ({
  status: "ESTIMATED",
  meaning: "Synthetische Annahme",
  per_day_now: size,
  per_day_settled: size * 2,
  added: { "30": size * 40, "365": size * 600 },
  days_until: { warning: 163, critical: 248, emergency: null },
  includes_rest: false,
  ...extra,
});

const size = (saved: number) => ({ bytes: 5e9, saved, share: 0.74 });
const way = (
  key: string,
  extra: Partial<StorageScenario> = {},
): StorageScenario => ({
  key,
  name: `Verfahren ${key}`,
  grade: "LOSSY",
  recommended: false,
  sizes: { status: "SIMULATED", now: size(0), horizons: { "365": size(7e10) } },
  risk: "Synthetisches Risiko",
  recovery: "Nicht möglich",
  ...extra,
});

const report = (extra: Partial<Report> = {}): Report => ({
  available: true,
  at: "2026-12-29T12:00:00+00:00",
  disk: { status: "MEASURED", total: 770e9, free: 98e9 },
  level: { level: "NORMAL", text: "Ausreichend freier Speicher" },
  limits: {
    WARNING: { free_gb: 50, days: 90 },
    CRITICAL: { free_gb: 25, days: 30 },
    EMERGENCY: { free_gb: 10, days: 7 },
  },
  database: { database_bytes: 548e6, schema_bytes: 157.6e6 },
  tables: [
    {
      name: "mi_score_history",
      rows: null,
      heap: 44e6,
      toast: 0,
      indexes: 3e6,
      total: 47e6,
    },
  ],
  forecast: {
    daily: {
      status: "UNKNOWN",
      complete: false,
      window: null,
      total: null,
      schema: null,
    },
    scenarios: {
      low: growth(118e6),
      expected: growth(150e6),
      high: growth(309e6),
    },
    days_left: {
      status: "UNKNOWN",
      days: null,
      at_most: false,
      reason: "NO_DAY_MEASURED",
    },
    basis: { regular_hours: 3, quality: "THIN" },
  },
  file: { status: "READ", points: 0, skipped_lines: 0, last_at: null },
  simulation: null,
  ...extra,
});

const show = (body: StorageReport) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(body), { status: 200 })),
  );
  return render(<Storage />);
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Speicher", () => {
  it("is one of the panels behind the page", () => {
    expect(VIEWS.map(([key]) => key)).toContain("speicher");
  });

  it("says what is not measured yet instead of a number", async () => {
    const { container } = show(report());
    expect(await screen.findByText("Ausreichend freier Speicher")).toBeTruthy();
    expect(container.textContent).toContain("98 GB");
    expect(container.textContent).toContain("157,6 MB");
    expect(container.textContent).toContain("Noch kein voller Tag gemessen");
    expect(container.textContent).toContain("braucht zwei Messungen");
    expect(container.textContent).toContain(
      "Es ist noch keine Messung festgehalten",
    );
    expect(container.textContent).toContain(
      "Es ist noch keine Simulation festgehalten",
    );
    expect(container.textContent).toContain("noch wenig");
    expect(container.textContent).toContain("rechnen ohne Zuwachs");
  });

  it("names the source of every growth figure", async () => {
    const base = report();
    const { container } = show(
      report({
        level: { level: "WARNING", text: "Speicher wird knapp" },
        forecast: {
          ...base.forecast,
          daily: {
            status: "ESTIMATED",
            complete: false,
            window: "6h",
            total: 480e6,
            schema: 250e6,
          },
          days_left: {
            status: "ESTIMATED",
            days: 71,
            at_most: true,
            reason: null,
          },
        },
        file: {
          status: "READ",
          points: 4,
          skipped_lines: 2,
          last_at: "2026-12-29T11:00:00+00:00",
        },
      }),
    );
    const pill = await screen.findByText("Speicher wird knapp");
    expect(pill.getAttribute("data-tone")).toBe("warn");
    expect(container.textContent).toContain(
      "geschätzt, aus sechs Stunden hochgerechnet",
    );
    expect(container.textContent).toContain("höchstens 71 Tage");
    expect(container.textContent).toContain(
      "geschätzt, falls jeder Tag wächst wie gemessen",
    );
    expect(container.textContent).toContain("nur diese Datenbank");
    expect(container.textContent).toContain("2 unlesbare Zeilen");
  });

  it("compares the ways of keeping and offers no switch for any", async () => {
    const { container } = show(
      report({
        simulation: {
          at: "2026-12-29T11:00:00+00:00",
          sample: { rows: 18_000, of_rows: 18_000, markets: 8_500 },
          scenarios: [
            way("R1", { grade: "LOSSLESS", recommended: true }),
            way("R4", {
              sizes: { status: "UNKNOWN", now: null, horizons: {} },
              periods: [7, 30, 90, 365].map((days) => ({
                days,
                grade: "LOSSY",
                sizes: way("x").sizes,
              })),
            }),
            way("R5", { grade: "NOT_VERIFIED" }),
          ],
        },
      }),
    );
    await screen.findByText("Verfahren R1");
    const row = (name: string) =>
      within(screen.getByText(name).closest("tr")!).getAllByRole("cell")[0]
        .textContent;
    expect(row("Verfahren R1")).toBe("Verlustfrei, geprüft");
    expect(row("Verfahren R5")).toBe("Nicht nachgewiesen");
    expect(row("Zeilen nach 30 Tagen entfernen")).toBe("Verlust von Belegen");
    expect(screen.queryByText("Zeilen nach 7 Tagen entfernen")).toBeNull();
    expect(screen.getAllByText("Empfohlen")).toHaveLength(1);
    expect(container.textContent).toContain("Nichts davon ist eingeschaltet");
    // It informs only: no button, form or field anywhere in it.
    expect(
      container.querySelectorAll("button, form, input, select"),
    ).toHaveLength(0);
    fireEvent.click(
      screen.getByText("Größe je Tabelle", { selector: "summary" }),
    );
    expect(screen.getByText("Bewertungsverlauf")).toBeTruthy();
  });

  it("keeps an unknown disk and a missing forecast unknown", async () => {
    const base = report();
    const none = growth(0, {
      status: "UNKNOWN",
      per_day_now: null,
      per_day_settled: null,
    });
    const { container } = show(
      report({
        disk: { status: "UNKNOWN", total: null, free: null },
        level: { level: "UNKNOWN", text: "Nicht bestimmbar" },
        forecast: {
          ...base.forecast,
          scenarios: { low: none, expected: none, high: none },
          basis: { regular_hours: 1, quality: "NONE" },
        },
        tables: [],
      }),
    );
    const pill = await screen.findByText("Nicht bestimmbar", {
      selector: ".mi-pill",
    });
    expect(pill.hasAttribute("data-tone")).toBe(false);
    expect(container.textContent).toContain(
      "Zu wenige vollständige Betriebsstunden",
    );
    expect(container.textContent).not.toContain("NaN");
  });

  it("shows an unknown forecast as unknown and a passed limit as passed", async () => {
    const base = report();
    const open = { warning: null, critical: null, emergency: null };
    show(
      report({
        file: {
          status: "FILE_TOO_LARGE",
          points: 0,
          skipped_lines: 0,
          last_at: null,
        },
        forecast: {
          ...base.forecast,
          scenarios: {
            low: growth(1e6, { status: "UNKNOWN", days_until: open }),
            expected: growth(1e6, { days_until: open }),
            high: growth(1e6, { days_until: { ...open, warning: 0 } }),
          },
        },
      }),
    );
    const line = async (name: string) =>
      (await screen.findByText(name)).closest("tr")!.textContent;
    expect(await line("Niedrig")).not.toContain("über zwei Jahre");
    expect(await line("Niedrig")).toContain("Keine Prognose möglich");
    expect(await line("Erwartet")).toContain("über zwei Jahre");
    expect(await line("Hoch")).toContain("bereits erreicht");
    expect(screen.getByText(/zu groß und wird nicht gelesen/)).toBeTruthy();
    expect(
      screen.getByRole("table", { name: "Geschätzter Zuwachs je Annahme" }),
    ).toBeTruthy();
  });

  it("writes decimal units and no zero for a missing size", () => {
    expect(bytes(null)).toBe("–");
    expect(bytes(0)).toBe("0 MB");
    expect(bytes(8_192)).toBe("< 0,1 MB");
    expect(bytes(999e6)).toBe("999 MB");
    expect(bytes(1e9)).toBe("1 GB");
    expect(bytes(-2.5e9)).toBe("-2,5 GB");
  });
});
