import { describe, expect, it } from "vitest";
import {
  EVIDENCE_LABEL,
  RULE_TEXT,
  apiNote,
  change,
  cleanSearch,
  clock,
  duration,
  label,
  levelEvidence,
  num,
  percent,
  plain,
  reasonLabel,
  ruleText,
  runOptionLabel,
  short,
  signalTitle,
  tokenListPath,
  valueClassEvidence,
  when,
  windowLabel,
  withRun,
  type RunCatalogEntry,
} from "@/lib/cockpit";
import { solanaTarget, untrustedText } from "@/lib/solana";

// Labelled UI fixture: synthetic values for helper tests only.
const BASE = "http://127.0.0.1:8100";
const RUN = "0a1b2c3d-0000-4000-8000-00000000000a";

describe("Pfade über den lesenden Proxy", () => {
  it("withRun hängt den Lauf an und ersetzt einen alten", () => {
    expect(withRun("overview", null)).toBe("overview");
    expect(withRun("overview", "all")).toBe("overview?run=all");
    expect(withRun("rug?limit=25&offset=0", RUN)).toBe(
      `rug?limit=25&offset=0&run=${RUN}`,
    );
    expect(withRun("rug?run=all&level=REVIEW", RUN)).toBe(
      `rug?run=${RUN}&level=REVIEW`,
    );
  });

  it("tokenListPath baut Filter, Sortierung, Suche und Seite als GET-Query", () => {
    expect(
      tokenListPath({
        run: null,
        sort: "age",
        phase: null,
        mode: null,
        priceQuality: null,
        search: "",
        offset: 0,
      }),
    ).toBe("launches?sort=age&limit=50&offset=0");
    expect(
      tokenListPath({
        run: RUN,
        sort: "score",
        phase: "MIGRATED",
        mode: "MAYHEM",
        priceQuality: "VERIFIED",
        search: " Syn<b>FAKE</b> ",
        offset: 50,
      }),
    ).toBe(
      `launches?sort=score&limit=50&offset=50&run=${RUN}&phase=MIGRATED&mode=MAYHEM&price_quality=VERIFIED&search=SynbFAKEb`,
    );
    // A search that cleans to nothing is not sent at all.
    expect(
      tokenListPath({
        run: null,
        sort: "age",
        phase: null,
        mode: null,
        priceQuality: null,
        search: "<>;'",
        offset: 0,
      }),
    ).toBe("launches?sort=age&limit=50&offset=0");
  });

  it("cleanSearch lässt nur Buchstaben, Ziffern, Leerzeichen, Punkt, Strich und Unterstrich zu", () => {
    expect(cleanSearch("  ab<c>d  ")).toBe("abcd");
    expect(cleanSearch("'; DROP TABLE x")).toBe("DROP TABLE x");
    expect(cleanSearch("Größe_1.2-x")).toBe("Größe_1.2-x");
    expect(cleanSearch("<script>")).toBe("script");
    expect(cleanSearch("x".repeat(80))).toHaveLength(64);
    expect(cleanSearch("")).toBe("");
  });
});

describe("Proxy-Allowlist der Intelligence-Sichten", () => {
  it("erlaubt runs, overview, quality, rug, monitoring und budget, sonst nichts", () => {
    for (const path of [
      "runs",
      "overview",
      "quality",
      "rug",
      "monitoring",
      "budget",
    ])
      expect(solanaTarget([path], new URLSearchParams(), BASE)?.pathname).toBe(
        `/api/solana/${path}`,
      );
    expect(solanaTarget(["rug", "extra"], new URLSearchParams(), BASE)).toBe(
      null,
    );
    expect(solanaTarget(["trade"], new URLSearchParams(), BASE)).toBe(null);
    expect(solanaTarget(["sign"], new URLSearchParams(), BASE)).toBe(null);
    expect(
      solanaTarget(["runs"], new URLSearchParams(), "http://user:pw@host"),
    ).toBe(null);
  });

  it("lässt run, search und level nur mit gültigen Werten durch", () => {
    const ok = solanaTarget(
      ["rug"],
      new URLSearchParams({
        run: RUN,
        level: "REVIEW",
        limit: "25",
        offset: "0",
        evil: "1",
      }),
      BASE,
    );
    expect(ok?.searchParams.get("run")).toBe(RUN);
    expect(ok?.searchParams.get("level")).toBe("REVIEW");
    expect(ok?.searchParams.get("limit")).toBe("25");
    expect(ok?.searchParams.get("evil")).toBeNull();
    expect(
      solanaTarget(
        ["overview"],
        new URLSearchParams("run=all"),
        BASE,
      )?.searchParams.get("run"),
    ).toBe("all");

    const bad = solanaTarget(
      ["rug"],
      new URLSearchParams({ run: "foo", level: "FRAUD" }),
      BASE,
    );
    expect(bad?.searchParams.get("run")).toBeNull();
    expect(bad?.searchParams.get("level")).toBeNull();
    expect(
      solanaTarget(
        ["overview"],
        new URLSearchParams({ run: RUN.toUpperCase() }),
        BASE,
      )?.searchParams.get("run"),
    ).toBeNull();

    const search = (value: string) =>
      solanaTarget(
        ["launches"],
        new URLSearchParams({ search: value }),
        BASE,
      )?.searchParams.get("search") ?? null;
    expect(search("Syn FAKE_1.2-x")).toBe("Syn FAKE_1.2-x");
    expect(search("<script>")).toBeNull();
    expect(search("a<b")).toBeNull();
    expect(search("x".repeat(65))).toBeNull();
    expect(search("")).toBeNull();
  });
});

describe("Deutsche Beschriftungen", () => {
  it("label übersetzt bekannte Codes, sagt Unbekannt und zeigt Neues unverändert", () => {
    expect(label("MEASURED")).toBe("Gemessen");
    expect(label("PENDING")).toBe("Ausstehend");
    expect(label("MISSING")).toBe("Fehlend");
    expect(label("CONTEXT")).toBe("Kontext");
    expect(label(null)).toBe("Unbekannt");
    expect(label(undefined)).toBe("Unbekannt");
    expect(label("")).toBe("Unbekannt");
    expect(label("UNKNOWN")).toBe("Unbekannt");
    expect(label("SYNTHETIC_NEW_CODE")).toBe("SYNTHETIC_NEW_CODE");
  });

  it("reasonLabel setzt Preisgründe aus Seite und Qualität zusammen", () => {
    expect(reasonLabel("REFERENCE_PRICE_VIRTUAL_ADJUSTED")).toBe(
      "Referenzpreis virtuell bereinigt",
    );
    expect(reasonLabel("END_PRICE_UNVERIFIED")).toBe("Endpreis unverifiziert");
    expect(reasonLabel("MODE_MAYHEM")).toBe("Mayhem-Modus");
    expect(reasonLabel("SYNTHETIC_REASON")).toBe("SYNTHETIC_REASON");
  });

  it("apiNote übersetzt bekannte Hinweise und zeigt unbekannte als begrenzten Klartext", () => {
    expect(
      apiNote("UNKNOWN is not risk-free; no level approves a trade."),
    ).toBe(
      "Unbekannt ist nicht risikofrei; keine Stufe ist eine Handelsfreigabe.",
    );
    expect(
      apiNote("A shared funder is a relation, not proof of common control."),
    ).toMatch(/kein Beweis gemeinsamer Kontrolle/);
    // Unknown notes are marked as untranslated original text, still bounded
    // and with control characters neutralised.
    const original = "Hinweis der Schnittstelle (englisch, nicht übersetzt): ";
    expect(apiNote("Synthetic <b>note</b>‮!")).toBe(
      `${original}Synthetic <b>note</b>?!`,
    );
    expect(apiNote("y".repeat(300))).toBe(`${original}${"y".repeat(240)}…`);
    expect(apiNote("z".repeat(30), 10)).toBe(`${original}${"z".repeat(10)}…`);
    // A coded note keeps the German label of its code and the English rest as
    // the original; a code-like first word without a separator is not a code.
    expect(
      apiNote("WALLET_DATABASE_NOT_CONFIGURED (SYNTH_URL is not set)"),
    ).toMatch(/^Dieses Cockpit ist ohne Wallet-Datenbank gestartet/);
    expect(apiNote("MODE_MAYHEM: synthetic explanation")).toBe(
      "Mayhem-Modus. Originalhinweis (englisch): synthetic explanation",
    );
    expect(apiNote("SYNTH_UNKNOWN_CODE")).toBe(
      "Code der Schnittstelle: SYNTH_UNKNOWN_CODE",
    );
    expect(apiNote("UNKNOWN is not risk-free.")).toBe(
      `${original}UNKNOWN is not risk-free.`,
    );
    expect(apiNote(null)).toBe(plain(null));
  });

  it("ruleText liefert die deutsche Regel und sonst den API-Text als Klartext", () => {
    expect(ruleText("MAYHEM_MODE", "levels", "CONTEXT")).toBe("Kontext");
    expect(ruleText("MAYHEM_MODE", "limit", "x")).toBe(
      RULE_TEXT.MAYHEM_MODE.limit,
    );
    expect(
      ruleText("SYNTHETIC_RULE", "origin", "Synthetic <i>origin</i>\u0000"),
    ).toBe("Synthetic <i>origin</i>?");
    expect(ruleText("SYNTHETIC_RULE", "limit", "w".repeat(500))).toBe(
      `${"w".repeat(400)}…`,
    );
    // Every catalog rule has German origin, limit and levels.
    for (const [code, text] of Object.entries(RULE_TEXT)) {
      expect(text.origin.length, code).toBeGreaterThan(10);
      expect(text.limit.length, code).toBeGreaterThan(10);
      expect(text.levels.length, code).toBeGreaterThan(3);
      expect(signalTitle(code), code).not.toBe(code);
    }
    expect(RULE_TEXT.MAYHEM_MODE.levels).toBe("Kontext");
    expect(signalTitle("SYNTHETIC_RULE")).toBe("SYNTHETIC_RULE");
  });

  it("ordnet Wertklassen und Stufen Evidenzklassen zu", () => {
    expect(valueClassEvidence("MEASURED")).toBe("measured");
    expect(valueClassEvidence("PENDING")).toBe("pending");
    expect(valueClassEvidence("MISSING")).toBe("missing");
    expect(valueClassEvidence("NOT_COMPARABLE")).toBe("excluded");
    expect(valueClassEvidence("MEASURED_WITHOUT_DQ")).toBe("excluded");
    expect(valueClassEvidence("TERMINAL_STATUS")).toBe("context");
    expect(EVIDENCE_LABEL[valueClassEvidence("PENDING")]).toBe("Ausstehend");
    expect(EVIDENCE_LABEL[valueClassEvidence("MISSING")]).toBe("Fehlend");
    expect(levelEvidence("REVIEW")).toBe("missing");
    expect(levelEvidence("WATCH")).toBe("pending");
    expect(levelEvidence("CONTEXT")).toBe("context");
  });
});

describe("Formatierung (de-DE, Europe/Berlin)", () => {
  it("formatiert Zahlen und sagt unbekannt statt 0", () => {
    expect(num(1234567)).toBe("1.234.567");
    expect(num(0)).toBe("0");
    expect(num(null)).toBe("unbekannt");
    expect(num(undefined)).toBe("unbekannt");
    expect(num(Number.NaN)).toBe("unbekannt");
    expect(percent(1, 3)).toBe("33,3 %");
    expect(percent(1, 0)).toBe("–");
  });

  it("formatiert Zeiten in Berliner Zeit", () => {
    expect(when("2026-12-06T11:59:00Z")).toBe("06.12.2026, 12:59:00");
    expect(clock("2026-12-06T11:59:00Z")).toBe("12:59:00");
    expect(clock("2026-07-01T10:00:00Z")).toBe("12:00:00");
    expect(when(null)).toBe("unbekannt");
    expect(when("kein Datum")).toBe("unbekannt");
    expect(clock(undefined)).toBe("unbekannt");
  });

  it("formatiert Änderungen, Dauern, Fenster und Kurzformen", () => {
    expect(change("0.5")).toBe("+50 %");
    expect(change("-0.825")).toMatch(/^[-−]82,5 %$/);
    expect(change("0")).toBe("0 %");
    expect(change(null)).toBe("unbekannt");
    expect(change("abc")).toBe("unbekannt");
    expect(duration(12.34)).toBe("12,3 s");
    expect(duration(125)).toBe("2 min");
    expect(duration(3600)).toBe("1 h");
    expect(duration(5400)).toBe("1 h 30 min");
    expect(duration(null)).toBe("unbekannt");
    expect(windowLabel(300)).toBe("5 min");
    expect(windowLabel("3600")).toBe("1 h");
    expect(windowLabel(86400)).toBe("1 d");
    expect(short("SyntheticMint1111111111111111111111111111111")).toBe(
      "Synt…1111",
    );
    expect(short("kurz")).toBe("kurz");
    expect(short(null)).toBe("unbekannt");
  });

  it("beschriftet einen Lauf im Lauf-Wähler", () => {
    const entry: RunCatalogEntry = {
      run_id: RUN,
      label: "SYNTH-RUN-A",
      approval_key: "SYNTHETIC_APPROVAL_A",
      mode: "LIVE_OBSERVE",
      is_fixture: true,
      started_at: "2026-12-06T10:00:00Z",
      scope_start: "2026-12-06T10:00:00Z",
      stopped_at: "2026-12-06T11:00:00Z",
      stop_reason: "DURATION_REACHED",
      duration_seconds: 3600,
      finished: true,
      launches: 1234,
      dq_records: "STORED",
      launch_quality_records: 1234,
      approval_credits_limit: 500,
      approval_requests_limit: 400,
      credits_reserved: 120,
      requests: 100,
    };
    expect(runOptionLabel(entry)).toBe(
      "SYNTH-RUN-A – 06.12.2026, 11:00:00 – 1.234 Launches",
    );
  });

  it("zeigt Provider-Text nur als begrenzten Klartext", () => {
    expect(untrustedText("a‮b\u0000c")).toBe("a?b?c");
    expect(untrustedText("x".repeat(100), 8)).toBe("xxxxxxxx…");
    expect(untrustedText("<img src=x onerror=alert(1)>")).toBe(
      "<img src=x onerror=alert(1)>",
    );
  });
});
