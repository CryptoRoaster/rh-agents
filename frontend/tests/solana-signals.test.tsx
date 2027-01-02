import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { SignalIntelligence } from "@/components/solana/ck/signals/area";
import { measured } from "@/components/solana/ck/signals/detail";
import { priceChange } from "@/components/solana/ck/signals/radar";
import { berlinDay } from "@/components/solana/ck/signals/performance";
import {
  atLeast,
  atMost,
  filtersOf,
  onWatchlist,
  captions,
  place,
  readWatchlist,
  signalPath,
  signalQuery,
  STAGES,
  toggleWatched,
  WATCH_LIMIT,
  type Gate,
} from "@/lib/signals";
import { solanaTarget } from "@/lib/solana";
import recorded from "./fixtures/signals.json";

// The answers' shapes were recorded from an isolated copy; every address and
// signature in the fixture is synthetic.
const nav = vi.hoisted(() => ({
  query: "",
  push: vi.fn(),
  replace: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  usePathname: () => "/solana/signal-intelligence",
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

const DATA = recorded as unknown as Record<string, Record<string, unknown>>;
const FIRST = (recorded.signals.items as { key: string; mint: string }[])[0];
const MINT = FIRST.mint;
const BASE = "http://127.0.0.1:1";
const NOW = Date.parse("2026-12-29T10:00:00Z");

let asked: string[] = [];
let answers: Record<string, unknown> = {};
// This jsdom has no working storage of its own.
const kept = new Map<string, string>();
beforeEach(() => {
  asked = [];
  answers = { ...DATA };
  kept.clear();
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => kept.get(key) ?? null,
    setItem: (key: string, value: string) => void kept.set(key, value),
    removeItem: (key: string) => void kept.delete(key),
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) => {
      asked.push(input);
      const path = input
        .replace("/api/solana/signal-intelligence", "")
        .replace(/^\//, "")
        .split("?")[0];
      const name = path.endsWith("/scenario")
        ? "scenario"
        : path.startsWith("signals/")
          ? "detail"
          : path;
      return new Response(JSON.stringify(answers[name]), { status: 200 });
    }),
  );
});
afterEach(() => {
  cleanup();
  nav.query = "";
  nav.push.mockReset();
  nav.replace.mockReset();
  vi.unstubAllGlobals();
});
const target = (path: string) => {
  const [route, query] = path.replace("/api/solana/", "").split("?");
  return solanaTarget(route.split("/"), new URLSearchParams(query), BASE);
};
const show = (query = "") => {
  nav.query = query;
  return render(<SignalIntelligence />);
};
const lastUrl = (mock: typeof nav.push) =>
  new URLSearchParams(String(mock.mock.lastCall?.[0]).split("?")[1]);

describe("Proxy der Signalrouten", () => {
  it("lässt jede Route des Backends durch und nichts daneben", () => {
    const key = "ab".repeat(32);
    for (const route of [
      "",
      "/signals",
      "/radar",
      "/pipeline",
      "/rejected",
      "/performance",
      "/research",
      "/methodology",
      `/signals/${key}`,
      `/signals/${key}/scenario`,
    ])
      expect(target(`signal-intelligence${route}`), route).not.toBeNull();
    for (const route of [
      "/run",
      "/activate",
      "/signals/12",
      `/signals/${key}/delete`,
      "/../wallets",
      "/performance/x",
    ])
      expect(target(`signal-intelligence${route}`), route).toBeNull();
  });

  it("verwirft eine unlesbare Auswahl ganz, statt sie still wegzulassen", () => {
    expect(target("signal-intelligence/signals?strategy=B")).not.toBeNull();
    for (const query of ["strategy=Z", "limit=-1", "mints=x", "sql=1"])
      expect(target(`signal-intelligence/signals?${query}`), query).toBeNull();
  });

  it("nimmt jeden Filter an, den die Seite anbietet", () => {
    const filters = filtersOf(
      new URLSearchParams(
        "strategy=D&column=REJECTED&market_class=NEW&phase=UPTREND&priority=HIGH" +
          "&security=PASS&quality=COMPLETE&sample=FORWARD&span=7d&q=abc&watched=1" +
          "&stage=FORWARD_TESTING",
      ),
    );
    expect(Object.keys(filters)).toHaveLength(12);
    const path = signalPath(
      "signals",
      signalQuery(filters, [MINT], NOW, { limit: "25", sort: "score" }),
    );
    const url = target(path);
    expect(url).not.toBeNull();
    expect(url?.searchParams.get("mints")).toBe(MINT);
    expect(url?.searchParams.get("since")).toMatch(/^2026-12-22T/);
  });

  it("übernimmt aus der Adresse keine unbekannten Werte", () => {
    expect(
      filtersOf(new URLSearchParams("strategy=Z&state=BOOM&span=9y&x=1")),
    ).toEqual({});
  });
});

describe("Merkliste", () => {
  it("bleibt im Browser, meldet Änderungen und fragt niemanden", () => {
    const heard = vi.fn();
    const stop = onWatchlist(heard);
    toggleWatched(MINT);
    expect(readWatchlist()).toEqual([MINT]);
    expect(heard).toHaveBeenCalled();
    toggleWatched(MINT);
    expect(readWatchlist()).toEqual([]);
    expect(asked).toEqual([]);
    stop();
  });

  it("übersteht beschädigte Einträge und hält ihre Grenze", () => {
    for (const [key] of kept) kept.delete(key);
    toggleWatched(MINT);
    const [key] = [...kept.keys()];
    kept.set(key, "{kaputt");
    expect(readWatchlist()).toEqual([]);
    kept.set(key, JSON.stringify([MINT, 5, "../x"]));
    expect(readWatchlist()).toEqual([MINT]);
    expect(WATCH_LIMIT).toBeLessThanOrEqual(100);
    const letters = "ABCDEFGHJKLMNPQRSTUVWXYZ";
    const full = Array.from(
      { length: WATCH_LIMIT },
      (_, i) => letters[i % 24] + letters[Math.floor(i / 24)] + "1".repeat(40),
    );
    kept.set(key, JSON.stringify(full));
    // A full list refuses the next token instead of dropping the oldest.
    expect(toggleWatched(MINT)).toBe(false);
    expect(readWatchlist()).toEqual(full);
    expect(toggleWatched(full[0])).toBe(true);
    expect(toggleWatched(MINT)).toBe(true);
  });

  it("fragt bei leerer Liste nicht nach allen Signalen", async () => {
    show("watched=1");
    expect(await screen.findByText("Die Merkliste ist leer.")).toBeTruthy();
    expect(asked.some((url) => /\/(signals|radar)/.test(url))).toBe(false);
  });
});

describe("Radar", () => {
  it("setzt höhere Priorität näher an die Mitte und ist wiederholbar", () => {
    const items = [90, 50, 5].map((priority, i) => ({
      key: `${i}`.repeat(64),
      priority,
    }));
    const far = (points: ReturnType<typeof place<(typeof items)[number]>>) =>
      points.map((point) => Math.hypot(point.x, point.y));
    const once = place(items, 250);
    const [near, middle, outer] = far(once);
    expect(near).toBeLessThan(middle);
    expect(middle).toBeLessThan(outer);
    expect(place(items, 250)).toEqual(once);
  });

  it("legt keinen Namen über eine andere Marke oder einen anderen Namen", () => {
    const at = (key: string, x: number, y: number) => ({
      item: { key },
      x,
      y,
    });
    const name = () => "AAAA…BBBB";
    const sides = (...points: ReturnType<typeof at>[]) =>
      Object.fromEntries(captions(points, name, 12, 244));
    expect(sides(at("a", 0, 0))).toEqual({ a: "start" });
    // A mark to the right moves the name to the left; one on each side drops it.
    expect(sides(at("a", 0, 0), at("b", 40, 3)).a).toBe("end");
    expect(
      sides(at("a", 0, 0), at("b", 40, 3), at("c", -40, 3)).a,
    ).toBeUndefined();
    expect(sides(at("a", 230, 0))).toEqual({ a: "end" });
    // The same point asked twice keeps its side.
    const twice = at("a", 0, 0);
    expect(sides(twice, twice)).toEqual({ a: "start" });
  });

  it("wählt einen Punkt per Klick und per Tastatur", async () => {
    const { container } = show();
    await screen.findByText("Signal-Radar");
    const points = container.querySelectorAll(".si-point");
    expect(points).toHaveLength(3);
    fireEvent.click(points[1]);
    const chosen = lastUrl(nav.replace).get("punkt");
    expect(chosen).toMatch(/^[0-9a-f]{64}$/);
    fireEvent.keyDown(points[2], { key: "Enter" });
    expect(lastUrl(nav.replace).get("punkt")).not.toBe(chosen);
    // The Tab key meets the highest priority first; Enter on the chosen point opens it.
    const items = recorded.radar.items as { key: string }[];
    expect(points[0].getAttribute("aria-pressed")).toBe("true");
    fireEvent.keyDown(points[0], { key: "Enter" });
    expect(lastUrl(nav.push).get("signal")).toBe(items[0].key);
  });
});

describe("Seite", () => {
  it("zeigt den Bestand ehrlich: nichts qualifiziert, nichts läuft", async () => {
    show();
    expect(
      await screen.findByText(/Kein Signal hat alle Pflichtprüfungen/),
    ).toBeTruthy();
    expect(screen.getByText("Nicht freigegeben")).toBeTruthy();
    expect(screen.getByText(/nachträglich aus aufgezeichneten/)).toBeTruthy();
    expect(screen.getByText(/A, B, C läuft/)).toBeTruthy();
  });

  it("nutzt jede Karte als Filter und nimmt ihn beim zweiten Klick zurück", async () => {
    show();
    fireEvent.click(await screen.findByRole("button", { name: /^Offen/ }));
    expect(lastUrl(nav.replace).get("column")).toBe("OPEN");
    cleanup();
    show("column=OPEN&seite=3");
    const card = await screen.findByRole("button", { name: /^Offen/ });
    expect(card.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(card);
    expect(lastUrl(nav.replace).get("column")).toBeNull();
    expect(lastUrl(nav.replace).get("seite")).toBeNull();
  });

  it("sucht erst nach einer Tippause", async () => {
    show();
    const box = await screen.findByRole("searchbox");
    fireEvent.change(box, { target: { value: "PEP" } });
    fireEvent.change(box, { target: { value: "PEPE" } });
    expect(nav.replace).not.toHaveBeenCalled();
    await act(() => new Promise((done) => setTimeout(done, 350)));
    expect(nav.replace).toHaveBeenCalledTimes(1);
    expect(lastUrl(nav.replace).get("q")).toBe("PEPE");
  });

  it("sortiert über den Spaltenkopf und kehrt um", async () => {
    show();
    fireEvent.click(await screen.findByRole("button", { name: /^Score/ }));
    expect(lastUrl(nav.replace).get("sort")).toBe("score");
    cleanup();
    show("sort=score");
    fireEvent.click(await screen.findByRole("button", { name: /^Score/ }));
    expect(lastUrl(nav.replace).get("richtung")).toBe("auf");
  });

  it("sagt, wenn der Speicher fehlt, und erfindet nichts", async () => {
    answers = Object.fromEntries(
      Object.keys(DATA).map((key) => [
        key,
        {
          available: false,
          reason: "SIGNAL_STORE_NOT_CONFIGURED",
          text: "Der Signalspeicher ist noch nicht eingerichtet.",
        },
      ]),
    );
    const { container } = show();
    expect(
      await screen.findAllByText(/Signalspeicher ist noch nicht eingerichtet/),
    ).toHaveLength(1);
    expect(container.querySelector(".si-kpi")).toBeNull();
    expect(container.querySelector(".si-point")).toBeNull();
  });

  it("zeigt eine leere Auswahl als leer", async () => {
    answers.signals = { ...DATA.signals, items: [], total: 0 };
    answers.radar = { ...DATA.radar, items: [], total: 0, hidden: 0 };
    show("strategy=E");
    expect(
      (await screen.findAllByText(/Kein Signal passt/)).length,
    ).toBeGreaterThan(0);
  });
});

describe("Befunde der Prüfung", () => {
  const type = (value: string) =>
    fireEvent.change(screen.getByRole("searchbox"), { target: { value } });
  const box = () => screen.getByRole<HTMLInputElement>("searchbox").value;
  const wait = (ms: number) =>
    act(() => new Promise((done) => setTimeout(done, ms)));

  it("verschluckt beim Tippen keine Leerzeichen und keine Zeichen", async () => {
    const { rerender } = show();
    await screen.findByRole("searchbox");
    type("moon ");
    await wait(350);
    nav.query = lastUrl(nav.replace).toString();
    type("moon c");
    rerender(<SignalIntelligence />);
    expect(box()).toBe("moon c");
    await wait(350);
    expect(lastUrl(nav.replace).get("q")).toBe("moon c");
    // The back button shows the search of the address again.
    nav.query = "q=other";
    rerender(<SignalIntelligence />);
    expect(box()).toBe("other");
  });

  it("sucht auch nach Sonderzeichen", () => {
    for (const q of ["$PEPE!", "50% + 1", "🚀", "a/b & c"]) {
      const filters = filtersOf(new URLSearchParams({ q }));
      const url = target(signalPath("signals", signalQuery(filters, [], NOW)));
      expect(url?.searchParams.get("q"), q).toBe(q);
    }
    expect(filtersOf(new URLSearchParams({ q: "a\u0000b" })).q).toBeUndefined();
  });

  it("zeigt jeden wirkenden Filter und nimmt ihn einzeln weg", async () => {
    show("reason=creator&state=UNRESOLVED&stage=FORWARD_TESTING");
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Filter Prüfung nicht bestanden entfernen",
      }),
    );
    const url = lastUrl(nav.replace);
    expect(url.get("reason")).toBeNull();
    expect(url.get("state")).toBe("UNRESOLVED");
    expect(screen.getByText(/Validierung: Vorwärtsprüfung läuft/)).toBeTruthy();
  });

  it("nimmt beim Wechsel der Ansicht nur dort sichtbare Filter nicht mit", async () => {
    show("ansicht=rejected&reason=creator&rejection=REQUIRED&seite=4");
    fireEvent.click(await screen.findByRole("button", { name: "Radar" }));
    expect(nav.push.mock.lastCall?.[0]).toBe("/solana/signal-intelligence");
    cleanup();
    show("state=UNRESOLVED&strategy=B");
    fireEvent.click(await screen.findByRole("button", { name: "Abgelehnt" }));
    expect(lastUrl(nav.push).toString()).toBe("strategy=B&ansicht=rejected");
  });

  it("öffnet die Signale eines Tokens ohne übrig gebliebene Filter", async () => {
    show(
      `signal=${FIRST.key}&reiter=evidence&strategy=A&security=PASS&seite=2`,
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: /Alle Signale dieses Tokens/,
        hidden: true,
      }),
    );
    expect(lastUrl(nav.push).toString()).toBe(`q=${MINT}`);
  });

  it("vergleicht Strategien nur innerhalb der gewählten Datenreihe", async () => {
    const all = recorded.research.deep.comparisons;
    for (const sample of ["secure", "research"]) {
      show(`ansicht=performance&reihe=${sample}`);
      const text = await screen.findByText(/^Direkte Unterschiede/);
      expect(
        text.closest("details")!.querySelectorAll("tbody tr"),
      ).toHaveLength(all.filter((x) => x.sample === sample).length);
      cleanup();
    }
  });

  it("sagt, wenn ein eigener Zeitraum nicht vollständig gerechnet ist", async () => {
    answers.performance = {
      ...DATA.performance,
      result: { ...recorded.performance.result, truncated: true },
    };
    show("ansicht=performance&zeitraum=custom&von=2026-12-20&bis=2026-12-28");
    expect(await screen.findByText("Nicht vollständig.")).toBeTruthy();
  });

  it("behält bei einem Ausfall den letzten Stand und sagt es", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      show();
      await screen.findByText("Signal-Radar");
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => new Response("", { status: 503 })),
      );
      await act(() => vi.advanceTimersByTimeAsync(61_000));
      expect(
        screen.getAllByText(/Aktualisierung fehlgeschlagen/).length,
      ).toBeGreaterThan(1);
      expect(screen.getByText("Signal-Radar")).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it("behält auch mit Zeitraumfilter den Stand derselben Frage, nie einer anderen", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const view = show("span=24h");
      await screen.findByText("Signal-Radar");
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => new Response("", { status: 503 })),
      );
      // The start of the span has moved on: another path, but the same question.
      await act(() => vi.advanceTimersByTimeAsync(121_000));
      expect(screen.getByText("Signal-Radar")).toBeTruthy();
      nav.query = "span=24h&strategy=B";
      view.rerender(<SignalIntelligence />);
      await act(() => vi.advanceTimersByTimeAsync(1_000));
      expect(screen.queryByText("Signal-Radar")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("nennt jedes Urteil der Vorwärtsprüfung, auch ein abgeschlossenes", async () => {
    const stages = Object.fromEntries(
      Object.entries(recorded[""].stages).map(([id, value]) => [
        id,
        { ...value, stage: id === "A" ? "FAILED" : "VALIDATED" },
      ]),
    );
    answers[""] = { ...DATA[""], stages };
    show();
    expect(
      await screen.findByText(
        `B, C, D, E ${STAGES.VALIDATED} · A ${STAGES.FAILED}`,
      ),
    ).toBeTruthy();
  });

  it("zeigt unter Abgelehnt keinen Zustandsfilter, der dort nicht wirkt", async () => {
    show("ansicht=rejected&column=SIGNAL");
    await screen.findByRole("button", { name: "Abgelehnt" });
    expect(screen.queryByLabelText("Zustand")).toBeNull();
    expect(screen.queryByText(/^Zustand:/)).toBeNull();
    cleanup();
    show("column=SIGNAL");
    expect(await screen.findByLabelText("Zustand")).toBeTruthy();
  });

  it("nennt den Kursverlauf vor dem Signal als Zahl mit Zeitraum", () => {
    expect(
      priceChange([
        [-60, -0.5],
        [0, 0],
      ]),
    ).toMatch(/^\+100,0.*in 60 s$/);
    expect(priceChange([])).toBe("nicht belegt");
    expect(priceChange([[0, 0]])).toBe("nicht belegt");
  });

  it("nennt Raster und Score-Probe als explorativ", async () => {
    show("ansicht=performance");
    expect(await screen.findByText(/heute bekannten Hinweisen/)).toBeTruthy();
    expect(screen.getByText(/nicht nachträglich\s+angepasst/)).toBeTruthy();
  });
});

describe("Pipeline und Ablehnungen", () => {
  it("hat sechs Spalten in fester Reihenfolge", async () => {
    const { container } = show("ansicht=pipeline");
    await screen.findByText("Signal-Pipeline");
    expect(
      [...container.querySelectorAll(".si-pipeline h3")].map(
        (x) => x.textContent,
      ),
    ).toEqual([
      "Beobachtung",
      "In Prüfung",
      "Paper-Signal",
      "Offen",
      "Beendet",
      "Abgelehnt",
    ]);
  });

  it("nennt je Ablehnung Grund, Prüfungen und Ergebnis", async () => {
    const { container } = show("ansicht=rejected&column=OPEN");
    await screen.findByText("Abgelehnte und abgelaufene Signale");
    const row = container.querySelector<HTMLElement>(".si-table tbody tr")!;
    const cell = (label: string) =>
      row.querySelector(`[data-label="${label}"]`)?.textContent ?? "";
    expect(cell("Grund").length).toBeGreaterThan(5);
    expect(cell("Nicht erfüllt").length).toBeGreaterThan(5);
    expect(cell("Ergebnis netto")).toContain("−");
    expect(cell("Einordnung")).toBe("Verlust vermieden");
    // A column chosen elsewhere must not silently empty this view.
    const url = asked.find((x) => x.includes("/rejected"));
    expect(url).not.toContain("column=");
  });
});

describe("Signaldetail", () => {
  const open = (tab = "") => show(`signal=${FIRST.key}&reiter=${tab}`);

  it("trennt, was beim Signal bekannt war, von dem, was danach kam", async () => {
    open();
    const dialog = await screen.findByRole("dialog", { hidden: true });
    await within(dialog).findByText("Entscheidung");
    const box = (title: string) =>
      within(dialog).getByText(title).closest("[data-time]");
    expect(box("Entscheidung")?.getAttribute("data-time")).toBe("decided");
    expect(box("Hypothetisches Ergebnis")?.getAttribute("data-time")).toBe(
      "after",
    );
  });

  it("sagt, wann das Signal vorlag und ob ein Einstieg erreichbar war", async () => {
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")! as HTMLElement;
    const text = card.textContent ?? "";
    expect(text).toContain("verspätet erkannt");
    expect(text).toContain("nicht aufgezeichnet"); // when a page showed it
    expect(text).toMatch(/Einstieg erreichbar\s*Nein \(/);
    expect(text).toMatch(/keine, seit .* abgelaufen/);
    expect(text).toMatch(/Fenster vor dem Signal\s*Geprüft, nicht belegt/);
    // The run stored it somewhere between two moments: a span, not a point.
    expect(text).toMatch(/Entscheidung gespeichert\s*zwischen .* und /);
    expect(text).toContain("durch Schranken belegt");
    // No bound for all evidence: what has no moment here is named.
    expect(text).toMatch(
      /Trade, Marktbewertung und Sicherheit spätestens lesbar ab.*geschätzt.*Hier nicht geprüft: Wallet-Historie, Beobachtungszeilen, Wallet-Beziehungen/,
    );
    expect(text).not.toContain("Letzter Beleg");
  });

  it("zeigt einen zeitlich unsicheren Fall nie als bestätigt", async () => {
    const timing = {
      ...(DATA.detail as { timing: object }).timing,
      labels: [{ key: "UNCERTAIN", text: "zeitlich nicht belegt" }],
      order: "NOT_PROVEN",
      reachable: "UNKNOWN",
      reasons: [],
    };
    answers.detail = { ...DATA.detail, timing };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")! as HTMLElement;
    const label = within(card).getByText("zeitlich nicht belegt");
    expect(label.getAttribute("data-kind")).toBe("open");
    expect(card.textContent).toMatch(/Einstieg erreichbar\s*Unbekannt/);
    expect(card.textContent).toMatch(/vor der Entscheidung\s*nicht belegt/);
  });

  it("nennt den Lauf eine untere Schranke und lässt Unbekanntes offen", async () => {
    const timing = {
      ...(DATA.detail as { timing: object }).timing,
      left_when_stored: null,
    };
    answers.detail = { ...DATA.detail, timing };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")!;
    // The moment is the beginning of the run that found it.
    expect(card.textContent).toContain("Erkannt, frühestens");
    expect(card.textContent).toMatch(
      /Restgültigkeit bei Speicherung, mindestens\s*unbekannt/,
    );
  });

  it.each([
    [95, "1 min 35 s"], // never the whole 2 min of its validity
    [59.96, "59,9 s"],
    [570, "9 min 30 s"],
    [-93, "keine, seit mindestens 1 min 33 s abgelaufen"],
    [-7_199, "keine, seit mindestens 1,9 h abgelaufen"],
  ])(
    "nennt bei %d s keine Restgültigkeit über dem Belegten",
    async (left, told) => {
      const timing = {
        ...(DATA.detail as { timing: object }).timing,
        left_when_stored: left,
      };
      answers.detail = { ...DATA.detail, timing };
      open();
      const label = await screen.findByText(
        "Restgültigkeit bei Speicherung, mindestens",
      );
      expect(label.parentElement!.textContent).toBe(
        `Restgültigkeit bei Speicherung, mindestens${told}`,
      );
    },
  );

  it("rundet eine Grenze nie über sie hinaus", () => {
    for (const s of [
      0, 0.3, 62.7, 89.99, 119.5, 626.7, 3_064.3, 5_399.5, 9_001,
    ]) {
      const value = (text: string) =>
        [...text.matchAll(/([\d.,]+) (s|min|h)/g)].reduce(
          (sum, [, n, unit]) =>
            sum +
            Number(n.replace(",", ".")) *
              ({ s: 1, min: 60, h: 3_600 }[unit] as number),
          0,
        );
      expect(value(atLeast(s))).toBeLessThanOrEqual(s + 1e-6);
      expect(value(atMost(s))).toBeGreaterThanOrEqual(s - 1e-6);
    }
    expect([atLeast(120), atMost(120), atMost(62.7)]).toEqual([
      "2 min",
      "2 min",
      "1 min 3 s",
    ]);
    expect(atMost(null)).toBe("unbekannt");
  });

  it("gilt für die erste Entscheidung und nennt die spätere, die qualifizierte", async () => {
    const first = (DATA.detail as { decisions: object[] }).decisions[0];
    const of = (seq: number, state: string) => ({
      ...first,
      seq,
      state,
      recorded_at: `2026-12-30T10:0${seq}:00+00:00`,
    });
    answers.detail = {
      ...DATA.detail,
      // In no order the page could rely on.
      decisions: [of(2, "PAPER_SIGNAL"), of(1, "WAITING_FOR_EVIDENCE")],
    };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")!;
    expect(card.textContent).toContain(
      "Alle Angaben hier gelten für die erste",
    );
    expect(card.textContent).toMatch(
      /Qualifiziert hat erst Nummer 2.*11:02:00/,
    );
    expect(card.textContent).toContain("Eine weitere Entscheidung folgte.");
  });

  it("zeigt jeden Zeitpunkt unter seinem eigenen Namen", async () => {
    const at = (minute: number) =>
      `2026-12-29T10:${String(minute).padStart(2, "0")}:00+00:00`;
    const timing = {
      ...(DATA.detail as { timing: object }).timing,
      event_at: at(1),
      received_at: at(2),
      detected_at: at(3),
      stored_at: at(4),
      stored_by: at(5),
      modelled_entry_at: at(7),
      earliest_entry_at: at(8),
      evidence_at: at(6),
    };
    answers.detail = { ...DATA.detail, timing };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")!;
    for (const [name, minute] of [
      ["Ereignis auf der Kette", "01"],
      ["Letzter genutzter Trade empfangen", "02"],
      ["Erkannt", "03"],
      ["Trade, Marktbewertung und Sicherheit spätestens lesbar ab", "06"],
      ["Modellierter Einstieg", "07"],
      ["Frühester belegter Einstieg", "08"],
    ])
      expect(card.textContent).toMatch(
        new RegExp(`${name}[^:]*?11:${minute}:00`),
      );
    expect(card.textContent).toMatch(
      /zwischen [^:]*11:04:00.* und [^:]*11:05:00/,
    );
  });

  it("nennt den längsten Abschnitt beim Namen und mit seiner Dauer", async () => {
    const timing = {
      ...(DATA.detail as { timing: object }).timing,
      slowest: { text: "Empfang bis Import", seconds: 42 },
    };
    answers.detail = { ...DATA.detail, timing };
    open();
    const row = (await screen.findByText("Längster belegter Abschnitt"))
      .parentElement!;
    expect(row.textContent).toMatch(/Empfang bis Import: 42\s*s/);
  });

  it("nennt eine nur geschätzte Reihenfolge nicht belegt", async () => {
    const timing = {
      ...(DATA.detail as { timing: object }).timing,
      order: "ADMISSIBLE",
      basis: "ESTIMATED",
      basis_text: "nur unter einer Annahme",
    };
    answers.detail = { ...DATA.detail, timing };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")!;
    expect(card.textContent).toMatch(
      /vor der Entscheidung\s*nicht belegt, geschätzt: nur unter einer Annahme/,
    );
    expect(card.textContent).not.toContain("ja, belegt");
  });

  it("nennt auch eine simulierte Reihenfolge nicht belegt", async () => {
    const timing = {
      ...(DATA.detail as { timing: object }).timing,
      order: "ADMISSIBLE",
      basis: "SIMULATED",
      left_when_stored: -20,
    };
    answers.detail = { ...DATA.detail, timing };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")!;
    expect(card.textContent).not.toContain("ja, belegt");
    expect(card.textContent).toMatch(/keine, seit mindestens 20\s*s/);
  });

  it("nennt einen Beleg, der nach der Entscheidung kam, beim Namen", async () => {
    const timing = {
      ...(DATA.detail as { timing: object }).timing,
      order: "INADMISSIBLE",
      basis: "RECORDED",
    };
    answers.detail = { ...DATA.detail, timing };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")!;
    expect(card.textContent).toContain("nein, der Beleg kam später");
    expect(card.textContent).not.toContain("ja, belegt");
  });

  it("verträgt Zeitangaben einer älteren Schnittstelle", async () => {
    const timing: Record<string, unknown> = {
      ...(DATA.detail as { timing: object }).timing,
    };
    for (const key of [
      "stored_by",
      "stored_basis",
      "evidence_at",
      "evidence_basis",
      "evidence_unchecked",
      "basis",
      "basis_text",
      "order",
      "class",
      "class_text",
    ])
      delete timing[key];
    answers.detail = { ...DATA.detail, timing };
    open();
    const card = (
      await screen.findByText("Zeitlicher Ablauf bis zur ersten Entscheidung")
    ).closest(".sr-box")!;
    expect(card.textContent).not.toMatch(/Invalid|undefined|NaN/);
    expect(card.textContent).toMatch(/Einordnung\s*nicht angegeben/);
    expect(card.textContent).toMatch(/vor der Entscheidung\s*nicht bestimmbar/);
  });

  it("zeigt ohne Zeitangaben keinen erfundenen Ablauf", async () => {
    answers.detail = { ...DATA.detail, timing: null };
    open();
    await screen.findByText("Entscheidung");
    expect(screen.queryByText(/Zeitlicher Ablauf/)).toBeNull();
  });

  it("hat vier Reiter mit Pfeiltasten", async () => {
    open();
    const tabs = await screen.findAllByRole("tab", { hidden: true });
    expect(tabs.map((x) => x.textContent)).toEqual([
      "Übersicht",
      "Belege",
      "Szenario",
      "Agenten",
    ]);
    fireEvent.keyDown(tabs[0], { key: "ArrowRight" });
    expect(lastUrl(nav.replace).get("reiter")).toBe("evidence");
  });

  it("zeigt Belege und Agenten ohne rohe Kennungen", async () => {
    for (const tab of ["evidence", "agents"]) {
      const { container } = open(tab);
      await screen.findByText(
        tab === "agents" ? "SENTINEL" : "Pflichtprüfungen",
      );
      const text = container.querySelector(".si-tabpanel")?.textContent ?? "";
      expect(text.replace("NOT_GRANTED", "")).not.toMatch(
        /\b(PASS|REJECTED|INCOMPLETE|STALE|[A-Z]{3,}_[A-Z_]+)\b/,
      );
      cleanup();
    }
  });

  it("rechnet ein Szenario neu, ohne das Signal zu ändern", async () => {
    open("scenario");
    await screen.findByText("Annahmen");
    const before = asked.length;
    fireEvent.change(screen.getByLabelText("Kosten"), {
      target: { value: "stress" },
    });
    await screen.findByText("Erwartung aus früheren Fällen");
    const fresh = asked.slice(before);
    expect(fresh.length).toBeGreaterThan(0);
    for (const url of fresh) expect(url).toContain("/scenario?");
    expect(fresh.at(-1)).toContain("cost=stress");
    expect(nav.replace).not.toHaveBeenCalled();
    for (const call of vi.mocked(fetch).mock.calls)
      expect(call[1]?.method ?? "GET").toBe("GET");
  });

  it("zeigt Messwerte in der Einheit ihrer Bedingung", () => {
    const gate = (key: string, value: unknown) =>
      measured({ key, value } as unknown as Gate);
    expect(gate("liquidity", 3_254_270_950)).toBe("3,25 SOL");
    expect(gate("limits", "0.197202")).toMatch(/^19,7/);
    expect(gate("creator", { sold: true, among_top: null })).toBe(
      "Verkauf aufgezeichnet",
    );
    expect(gate("program", null)).toBeNull();
  });
});

describe("Performance und Methodik", () => {
  it("stellt fünf Strategien nebeneinander und addiert sie nicht", async () => {
    const { container } = show("ansicht=performance");
    await screen.findByText("Fünf Strategien im Vergleich");
    expect(container.querySelectorAll(".si-compare thead th")).toHaveLength(6);
    expect(screen.getByText(/werden nicht addiert/)).toBeTruthy();
    expect(
      await screen.findByText(/eigene Rechnung, nicht die Summe/),
    ).toBeTruthy();
    expect(screen.queryByText(/Summe aller Strategien/)).toBeNull();
  });

  it("fragt einen eigenen Zeitraum erst mit gültigen Tagen ab", async () => {
    show("ansicht=performance&zeitraum=custom&von=2026-12-28&bis=2026-12-20");
    await screen.findByText(/Das Ende muss nach dem Beginn liegen/);
    expect(asked.some((x) => x.includes("/performance"))).toBe(false);
    cleanup();
    show("ansicht=performance&zeitraum=custom&von=2026-12-28&bis=2026-12-28");
    await screen.findByText("Fünf Strategien im Vergleich");
    const url = asked.find((x) => x.includes("/performance"))!;
    expect(target(url)?.searchParams.get("since")).toBe("2026-12-27T23:00:00Z");
    expect(target(url)?.searchParams.get("until")).toBe("2026-12-28T23:00:00Z");
  });

  it("rechnet Berliner Tage auch über die Zeitumstellung", () => {
    expect(berlinDay("2026-07-01")).toBe("2026-06-30T22:00:00Z");
    expect(berlinDay("2026-03-29")).toBe("2026-03-28T23:00:00Z");
    expect(berlinDay("2026-03-29", true)).toBe("2026-03-29T22:00:00Z");
    expect(berlinDay("2026-10-25", true)).toBe("2026-10-25T23:00:00Z");
    expect(berlinDay("morgen")).toBeNull();
  });

  it("erklärt Strategien, Zustände, Score und Grenzen", async () => {
    show("ansicht=method");
    for (const title of [
      "Fünf Strategien",
      "Zustände eines Signals",
      "Score, höchstens 100 Punkte",
      "Erwartungswert und Unsicherheit",
      "Kosten und Ausführung",
      "Datenqualität und Grenzen",
      "Validierungsstufen",
    ])
      expect(await screen.findByText(title)).toBeTruthy();
  });
});
