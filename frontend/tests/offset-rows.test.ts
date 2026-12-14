import { describe, expect, it } from "vitest";
import { offsetRows } from "@/lib/agents-api";

// SYNTHETIC counts: they exercise the table rows, they describe no real run.
describe("offsetRows", () => {
  it("keeps one row per fixed offset", () => {
    const rows = offsetRows({
      "120": { BLOCKED: 2 },
      "60": { BLOCKED: 1, DEFERRED: 3 },
    });
    expect(rows.map((row) => row.label)).toEqual(["+60 s", "+120 s"]);
    expect(rows[0].counts).toEqual({ BLOCKED: 1, DEFERRED: 3 });
  });

  it("sums an event-driven run into the windows between fixed offsets", () => {
    const byOffset: Record<string, Record<string, number>> = {};
    let total = 0;
    for (let second = 60; second <= 1000; second += 3) {
      byOffset[String(second)] = { DEFERRED: 1 };
      total += 1;
    }
    const rows = offsetRows(byOffset);
    expect(rows.map((row) => row.label)).toEqual([
      "bis +60 s",
      "+61…120 s",
      "+121…240 s",
      "+241…360 s",
      "+361…600 s",
      "+601…900 s",
      "> +900 s",
    ]);
    // Every decision is counted exactly once.
    expect(rows.reduce((sum, row) => sum + (row.counts.DEFERRED ?? 0), 0)).toBe(
      total,
    );
    expect(rows[0].counts.DEFERRED).toBe(1);
  });

  it("returns no rows for a run without the breakdown", () => {
    expect(offsetRows(undefined)).toEqual([]);
  });
});
