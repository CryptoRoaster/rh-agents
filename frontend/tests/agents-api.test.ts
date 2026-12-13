import { describe, expect, it } from "vitest";
import { agentsTarget, share, topEntries } from "@/lib/agents-api";

const BASE = "http://127.0.0.1:8120";
const RUN = "20261211T193312Z-STRICT-17fe2bcb";

describe("Agenten-Proxy", () => {
  it("leitet nur die lesenden Registry- und Offline-Pfade weiter", () => {
    const empty = new URLSearchParams();
    expect(String(agentsTarget([], empty, BASE))).toBe(`${BASE}/api/agents`);
    expect(String(agentsTarget(["ATLAS"], empty, BASE))).toBe(
      `${BASE}/api/agents/ATLAS`,
    );
    expect(String(agentsTarget(["offline", "runs", RUN], empty, BASE))).toBe(
      `${BASE}/api/agents/offline/runs/${RUN}`,
    );
    expect(
      agentsTarget(["offline", "runs", RUN, "decisions", "7"], empty, BASE),
    ).not.toBeNull();
    for (const path of [
      ["EXECUTOR"],
      ["offline", "runs", "..", "etc"],
      ["offline", "runs", RUN, "manifest.json"],
      ["admin"],
    ])
      expect(agentsTarget(path, empty, BASE)).toBeNull();
  });

  it("reicht eine Referenzlauf-Wahl nur als gültige Lauf-Kennung weiter", () => {
    const pick = agentsTarget([], new URLSearchParams({ run: RUN }), BASE)!;
    expect(pick.searchParams.get("run")).toBe(RUN);
    for (const bad of ["../etc", `${RUN}x`, "LIVE04", ""])
      expect(
        agentsTarget(
          [],
          new URLSearchParams({ run: bad }),
          BASE,
        )!.searchParams.has("run"),
      ).toBe(false);
  });

  it("übernimmt nur bekannte, gültige Abfrageparameter", () => {
    const url = agentsTarget(
      ["offline", "runs", RUN, "cases"],
      new URLSearchParams({
        disposition: "DEFERRED",
        limit: "20",
        offset: "x",
        evil: "1",
      }),
      BASE,
    )!;
    expect([...url.searchParams.keys()].sort()).toEqual([
      "disposition",
      "limit",
    ]);
  });

  it("verweigert Zugangsdaten und fremde Protokolle in der Basis-URL", () => {
    const empty = new URLSearchParams();
    expect(agentsTarget([], empty, "http://user:pw@127.0.0.1:8120")).toBeNull();
    expect(agentsTarget([], empty, "file:///etc")).toBeNull();
  });

  it("rechnet Anteile ohne Division durch null und sortiert stabil", () => {
    expect(share(0, 0)).toBe(0);
    expect(share(1, 3)).toBe(33.3);
    expect(topEntries({ B: 2, A: 2, C: 5 }, 2)).toEqual([
      ["C", 5],
      ["A", 2],
    ]);
  });
});
