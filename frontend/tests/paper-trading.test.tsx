import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { CockpitShell } from "@/components/solana/ck/shell";
import { PaperTradingArea } from "@/components/solana/ck/areas/paper-trading";
import {
  allPositions,
  chosenPilot,
  hold,
  midPrice,
  pilotPath,
  ratio,
  shortMint,
  sol,
  word,
  type Book,
  type MissingBook,
  type PaperCatalog,
  type PilotSummary,
  type PilotView,
  type Position,
} from "@/lib/paper-trading";
import { solanaTarget } from "@/lib/solana";

const nav = vi.hoisted(() => ({
  pathname: "/solana/paper-trading",
  query: "",
  replace: vi.fn(),
}));
vi.mock("next/navigation", () => ({
  usePathname: () => nav.pathname,
  useRouter: () => ({ replace: nav.replace }),
  useSearchParams: () => new URLSearchParams(nav.query),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  nav.query = "";
  nav.replace.mockReset();
});

// Labelled UI fixture: synthetic pilots for component tests only. Mints,
// times and lamport figures are invented; nothing is read from a pilot run.
const MINT_A = "SyntheticMintA111111111111111111111111111pump";
const MINT_B = "SyntheticMintB222222222222222222222222222pump";
const START = "2026-12-18T16:00:00+00:00";
const END = "2026-12-18T16:30:00+00:00";

function closed(
  rule: Book["rule"],
  fill: string,
  net: number,
  mint = MINT_A,
): Position {
  return {
    rule,
    follow: 2,
    mint,
    status: "CLOSED",
    entry: {
      decision_at: fill,
      fill_at: fill,
      mid_lamports_per_raw_token: "0.0000500",
      lamports_in: 100_000_000,
      tokens_minimum: 1_900_000_000_000,
    },
    agents_at_entry: {
      vector: "ANALYTICAL_SETUP",
      pulse: "TRIGGERED",
      commander_operational: "OBSERVE_MODE",
      commander_paper: "HYPOTHETICAL_ENTER",
      failed: [],
    },
    sentinel_at_entry: ["MODE_NOT_EXECUTABLE"],
    security: {
      verified_at_entry: true,
      conditions: ["SECURITY_VERIFIED", "HOLDER_CONCENTRATION_WITHIN_LIMIT"],
    },
    exit: {
      reason: "TAKE_PROFIT",
      decision_at: "2026-12-18T16:20:00+00:00",
      fill_at: "2026-12-18T16:20:05+00:00",
      mid_lamports_per_raw_token: "0.0000650",
      return_mid: "0.3000",
      hold_seconds: 60,
      exit_real_sol_lamports: 20_000_000_000,
      sell_expected_lamports: 125_000_000,
      sell_minimum_lamports: 123_000_000,
    },
    result: {
      pnl_before_costs_lamports: net + 8_000_000,
      pnl_after_curve_fees_lamports: net + 4_000_000,
      pnl_after_all_costs_lamports: net,
    },
    costs: {
      curve_fees_and_impact_lamports: 4_000_000,
      haircut_network_and_rent_lamports: 4_000_000,
      total_lamports: 8_000_000,
      haircut_lamports: 1_790_720,
      network_fees_lamports: 210_000,
      rent_lamports: 1_999_280,
    },
  };
}

const UNRESOLVED: Position = {
  ...closed("FIRST_SECURE_INSTANT", "2026-12-18T16:05:00+00:00", 0, MINT_B),
  status: "UNRESOLVED",
  exit: null,
  result: null,
  costs: null,
  unresolved: {
    reason: "UNEVIDENCED_NO_PROVEN_EXIT_STATE",
    last_quoted_state_at: "2026-12-18T16:06:00+00:00",
    note: "no proven exit state",
  },
};

function book(rule: Book["rule"], positions: Position[] | null): Book {
  const done = (positions ?? []).filter((p) => p.status === "CLOSED");
  const open = (positions ?? []).filter((p) => p.status === "UNRESOLVED");
  const net = done.reduce(
    (s, p) => s + (p.result?.pnl_after_all_costs_lamports ?? 0),
    0,
  );
  return {
    rule,
    available: true,
    rule_text: `synthetic rule ${rule}`,
    capital_lamports: 1_000_000_000,
    portfolio_value_lamports: open.length ? null : 1_000_000_000 + net,
    portfolio_basis: open.length
      ? "NOT_PROVABLE_OPEN_POSITION_WITHOUT_EXIT"
      : "CAPITAL_PLUS_REALIZED_ALL_CLOSED",
    virtual_cash_end_lamports: null,
    realized_pnl_lamports: net,
    unrealized_pnl_lamports: open.length ? null : 0,
    unrealized_basis: open.length ? "NOT_PROVABLE" : "NO_OPEN_POSITION",
    pnl_before_costs_lamports: net + 8_000_000 * done.length,
    pnl_after_curve_fees_lamports: net + 4_000_000 * done.length,
    pnl_after_all_costs_lamports: net,
    costs_lamports: {
      curve_fees_and_impact: 4_000_000 * done.length,
      haircut_network_and_rent: 4_000_000 * done.length,
    },
    entries: (positions ?? []).length,
    closed_trades: done.length,
    unresolved_positions: open.length,
    wins: done.length,
    losses: 0,
    hit_rate: done.length ? "1.0000" : null,
    max_drawdown_lamports: done.length ? 0 : null,
    hold_seconds: done.length ? { min: 60, max: 60 } : null,
    mean_hold_seconds: done.length ? 60 : null,
    best_trade_lamports: done.length ? net : null,
    worst_trade_lamports: done.length ? net : null,
    entry_refusals: {},
    decisions: 10,
    positions,
    positions_reason:
      positions === null ? "READ_AGAIN_DIFFERS_FROM_STUDY" : null,
    equity: {
      basis: "REALIZED",
      points: [
        { at: START, lamports: 1_000_000_000, event: "START", follow: null },
        ...done.map((p) => ({
          at: p.exit?.fill_at ?? null,
          lamports: 1_000_000_000 + net,
          event: "EXIT" as const,
          follow: 2,
        })),
        ...(open.length
          ? []
          : [
              {
                at: END,
                lamports: 1_000_000_000 + net,
                event: "END" as const,
                follow: null,
              },
            ]),
      ],
      unresolved_from: open.length ? (open[0].entry.fill_at ?? null) : null,
      complete: open.length === 0,
    },
    sample: {
      closed_trades: done.length,
      sufficient: false,
      note: "too few trades",
    },
  };
}

function view(overrides: Partial<PilotView> = {}): PilotView {
  return {
    id: "stream-paper-pilot-03",
    number: 3,
    approval_id: "SYNTHETIC_PILOT_03",
    run_id: "00000000-0000-4000-8000-000000000003",
    code_sha: "f".repeat(40),
    plan_digest: "d",
    study: {
      name: "stream-paper-synthetic.json",
      version: "stream-paper-evaluation-v2",
      written_at: END,
      claim: "synthetic",
      trade_release: "NOT_GRANTED",
    },
    replay: { equivalent: true },
    recompute: { status: "MATCH" },
    files: { "run.out": "READ", study: "READ" },
    last_data_at: END,
    terms: {
      virtual_capital_lamports: 1_000_000_000,
      entry_lamports: 100_000_000,
      take_profit: "0.25",
      stop_loss: "-0.20",
      max_hold_seconds: 300,
      haircut_bps: 100,
      network_fee_lamports_per_side: 105_000,
      token_account_rent_lamports: 2_039_280,
      rules: "paper-stream-pilot-v2",
    },
    books: [
      book("AGENTS", [
        closed("AGENTS", "2026-12-18T16:19:00+00:00", 22_000_000),
      ]),
      book("FLOW_MOMENTUM", [
        closed("FLOW_MOMENTUM", "2026-12-18T16:17:00+00:00", 16_000_000),
      ]),
      book("FIRST_SECURE_INSTANT", [UNRESOLVED]),
    ],
    activity: {
      discovery: { new_curves: 400 },
      selection: {
        pool: 404,
        by_origin: { RUN: 400, HISTORY: 4 },
        screens: 5,
        holder_reads: 4,
        states: { FOLLOWED: 3, "REJECTED:ILLIQUID": 60 },
      },
      candidates: {
        pool: 404,
        screened_curves: 200,
        passed_screen: 9,
        follows: 3,
        eligible_instants: 40,
        holder_reads: 4,
        screens: 5,
        last_refusal_per_curve: { LIQUIDITY_BELOW_MIN: 90, MAYHEM_CURVE: 80 },
        left_pool: { ILLIQUID: 60 },
        final_states: { FOLLOWED: 3, "REJECTED:ILLIQUID": 60 },
      },
      chosen: [
        {
          mint: MINT_A,
          origin: "RUN",
          state: "FOLLOWED",
          detected_at: START,
          screened_at: START,
          screen: "screen:2",
          real_sol_lamports: 15_000_000_000,
          inflow_lamports: 1_000_000_000,
          inflow_sol_per_minute: "1.5",
          top10_share_excl_curve: "0.20",
        },
      ],
      follows: [
        {
          number: 2,
          mint: MINT_A,
          trades: 120,
          coverage: "CONTINUOUS",
          join: "POST_LAUNCH",
          mayhem: false,
          release_reason: "STREAM_END",
        },
      ],
      eligible_instants: 40,
      decisions: 40,
      security: {
        instants: { evaluated: 40, verified: 40 },
        required_evidence_missing: {},
        optional_analysis_missing: {},
      },
      agents: {
        usable: { ATLAS: 40, PULSE: 3 },
        verdicts: null,
        commander: { OBSERVE_MODE: 40 },
        sentinel: null,
        pulse_triggers: 3,
        vector_setups: 15,
        executions_forwarded: 0,
      },
      resources: {
        reserved_credits: { used: 280, limit: 321 },
        http_reads: { used: 9, limit: 12 },
        messages: { used: 2000, limit: 10000 },
        bytes: { used: 1_000_000, limit: 10_000_000 },
        subscriptions: { used: 5, limit: 8 },
        estimated_credits: 40,
        estimate_label: "ESTIMATE",
        trades_received: 150,
        run_seconds: 1800,
      },
    },
    no_trade_causes: [],
    warnings: [],
    status: {
      phase: "COMPLETED",
      approval_id: "SYNTHETIC_PILOT_03",
      approval: "RETIRED",
      approval_state_after: "CONSUMED",
      exit_code: "0",
      started_at: START,
      ended_at: END,
      duration_seconds: 1800,
      planned_end_at: END,
      stream_end: "RUN_TIME_REACHED",
      stop_reason: null,
      halted: false,
      watchdog: { event: "observer_gone", at: END },
      progress: null,
    },
    label: "HYPOTHETICAL_NOT_EXECUTABLE",
    claim: "synthetic",
    trade_release: "NOT_GRANTED",
    read_at: "2026-12-18T18:00:00+00:00",
    ...overrides,
  };
}

const MISSING = (rule: Book["rule"]): MissingBook => ({
  rule,
  available: false,
  reason: "NOT_IN_STUDY",
});

const NO_TRADE: PilotView = view({
  id: "stream-paper-pilot-01",
  number: 1,
  books: [
    book("AGENTS", []),
    MISSING("FLOW_MOMENTUM"),
    MISSING("FIRST_SECURE_INSTANT"),
  ],
  no_trade_causes: [
    { code: "STREAM_END:MESSAGE_CAP", detail: null },
    {
      code: "FOLLOW_NOT_FULLY_PROVEN",
      detail: {
        follow: 1,
        join: "PARTIAL:MISSING_IN_WINDOW_EXCEEDS_LIMIT",
        coverage: "GAPPED",
        trades: 288,
      },
    },
    { code: "NO_ELIGIBLE_DECISION_INSTANT", detail: null },
  ],
});

function summary(v: PilotView): PilotSummary {
  return {
    id: v.id,
    number: v.number,
    approval_id: v.approval_id,
    phase: v.status.phase,
    approval: v.status.approval,
    started_at: v.status.started_at,
    ended_at: v.status.ended_at,
    stream_end: v.status.stream_end,
    evaluated: v.study !== null,
    books: v.books.map((b) =>
      b.available
        ? {
            rule: b.rule,
            available: true,
            entries: b.entries,
            closed_trades: b.closed_trades,
            unresolved_positions: b.unresolved_positions,
            pnl_after_all_costs_lamports: b.pnl_after_all_costs_lamports,
          }
        : {
            rule: b.rule,
            available: false,
            entries: null,
            closed_trades: null,
            unresolved_positions: null,
            pnl_after_all_costs_lamports: null,
          },
    ),
    warnings: v.warnings,
    last_data_at: v.last_data_at,
  };
}

function catalog(views: PilotView[], running: string[] = []): PaperCatalog {
  return {
    view: "paper-trading-view-v1",
    root_found: true,
    pilots: views.map(summary),
    default_pilot: running[0] ?? views[0]?.id ?? null,
    latest_completed:
      views.find((v) => v.status.phase === "COMPLETED")?.id ?? null,
    running,
    open_approvals: [],
    label: "HYPOTHETICAL_NOT_EXECUTABLE",
    claim: "synthetic",
    trade_release: "NOT_GRANTED",
    read_at: "2026-12-18T18:00:00+00:00",
    scope: "one book per pilot",
  };
}

type Table = Record<string, unknown>;

function serve(table: Table, failing: Record<string, number> = {}) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    void init;
    const url = new URL(String(input), "http://cockpit.test");
    const path = url.pathname.replace(/^\/api\/solana\//, "");
    if (path in failing) return new Response("{}", { status: failing[path] });
    if (!(path in table)) return new Response("{}", { status: 404 });
    return new Response(JSON.stringify(table[path]), { status: 200 });
  });
}

const BASE: Table = {
  status: {
    connection: { display_mode: "DISCONNECTED", reason: null },
    databases: [],
    observer_now: null,
  },
  runs: {
    runs: [],
    default_run_id: null,
    unattributed_launches: 0,
    overlaps: [],
    attribution: "",
  },
};

function show(table: Table, failing: Record<string, number> = {}) {
  const fetch = serve({ ...BASE, ...table }, failing);
  vi.stubGlobal("fetch", fetch);
  const result = render(
    <CockpitShell>
      <PaperTradingArea />
    </CockpitShell>,
  );
  return { fetch, ...result };
}

function readOnly(fetch: ReturnType<typeof serve>) {
  expect(fetch.mock.calls.length).toBeGreaterThan(0);
  for (const [input, init] of fetch.mock.calls) {
    expect(init?.method ?? "GET").toBe("GET");
    expect(init?.body ?? null).toBeNull();
    expect(String(input).startsWith("/api/solana/")).toBe(true);
  }
}

function bookCard(rule: string) {
  return screen.getByRole("region", { name: `Buch ${rule}` });
}

function fact(scope: HTMLElement, term: string): string {
  const node = Array.from(scope.querySelectorAll("dt")).find(
    (item) => item.textContent === term,
  );
  if (!node) throw new Error(`Kein Eintrag ${term}`);
  return node.nextElementSibling?.textContent ?? "";
}

describe("Paper-Trading-Helfer", () => {
  it("formatiert Lamports als SOL und nennt Fehlendes statt Null", () => {
    expect(sol(22_198_897, { sign: true })).toBe("+0,0222 SOL");
    expect(sol(-5_000_000, { sign: true })).toBe("-0,0050 SOL");
    expect(sol(1_000_000_000)).toBe("1,0000 SOL");
    expect(sol(null)).toBe("nicht belegt");
    expect(ratio("0.3068", { sign: true })).toBe("+30,7 %");
    expect(ratio(null)).toBe("nicht belegt");
    expect(midPrice("0.00009759408188218676964643462036")).toBe("0,00009759");
    expect(shortMint(MINT_A)).toBe("Synt…pump");
    expect(hold(150)).toBe("2 min 30 s");
    expect(hold(45)).toBe("45 s");
    expect(hold(null)).toBe("nicht belegt");
  });

  it("wählt nur bekannte Piloten und baut nur gültige Pfade", () => {
    const cat = catalog([view(), NO_TRADE]);
    expect(chosenPilot(null, cat)).toBe("stream-paper-pilot-03");
    expect(chosenPilot("stream-paper-pilot-01", cat)).toBe(
      "stream-paper-pilot-01",
    );
    expect(chosenPilot("stream-paper-pilot-99", cat)).toBe(
      "stream-paper-pilot-03",
    );
    expect(chosenPilot(null, null)).toBeNull();
    expect(pilotPath("stream-paper-pilot-03")).toBe(
      "paper-trading/stream-paper-pilot-03",
    );
    expect(pilotPath("../etc")).toBeNull();
    expect(pilotPath("stream-paper-pilot-3")).toBeNull();
  });

  it("lässt nur die lesenden Paper-Pfade durch den Proxy", () => {
    const empty = new URLSearchParams();
    expect(solanaTarget(["paper-trading"], empty)?.pathname).toBe(
      "/api/solana/paper-trading",
    );
    expect(
      solanaTarget(["paper-trading", "stream-paper-pilot-03"], empty)?.pathname,
    ).toBe("/api/solana/paper-trading/stream-paper-pilot-03");
    expect(solanaTarget(["paper-trading", "..", "status"], empty)).toBeNull();
    expect(solanaTarget(["paper-trading", "start"], empty)).toBeNull();
  });

  it("hält die Bücher getrennt und sortiert Positionen nach Einstieg", () => {
    const positions = allPositions(view().books);
    expect(positions.map((p) => p.rule)).toEqual([
      "FIRST_SECURE_INSTANT",
      "FLOW_MOMENTUM",
      "AGENTS",
    ]);
    expect(word("STREAM_END:MESSAGE_CAP")).toBe(
      "Laufende: Nachrichtenlimit erreicht",
    );
    expect(word("<b>x</b>\u202e")).toBe("<b>x</b>?");
  });
});

describe("Paper Trading", () => {
  it("steht in der Hauptnavigation und zeigt den jüngsten Lauf", async () => {
    const pilot = view();
    const { fetch } = show({
      "paper-trading": catalog([pilot, NO_TRADE]),
      "paper-trading/stream-paper-pilot-03": pilot,
    });
    const sidebar = screen.getByRole("navigation", { name: "Hauptnavigation" });
    const link = within(sidebar).getByRole("link", { name: "Paper Trading" });
    expect(link.getAttribute("href")).toBe("/solana/paper-trading");
    expect(link.getAttribute("aria-current")).toBe("page");
    expect(
      screen.getByRole("heading", { level: 1, name: "Paper Trading" }),
    ).toBeTruthy();
    // its pilots are no observation runs: no run selection on this page
    expect(screen.queryByRole("combobox", { name: /Lauf/ })).toBeNull();
    await screen.findByRole("region", { name: "Buch AGENTS" });
    expect(screen.getByRole("combobox", { name: "Pilot" })).toHaveProperty(
      "value",
      "stream-paper-pilot-03",
    );
    readOnly(fetch);
  });

  it("zeigt die drei Bücher getrennt mit Netto, Kosten und Trefferquote", async () => {
    const pilot = view();
    show({
      "paper-trading": catalog([pilot]),
      "paper-trading/stream-paper-pilot-03": pilot,
    });
    const agents = await screen.findByRole("region", { name: "Buch AGENTS" });
    expect(agents.textContent).toContain("+0,0220 SOL");
    expect(fact(agents, "Startkapital")).toBe("1,0000 SOL");
    expect(fact(agents, "Portfoliowert")).toBe("1,0220 SOL");
    expect(fact(agents, "Trefferquote")).toBe("100,0 %");
    expect(fact(agents, "Max. Drawdown")).toBe("0,0000 SOL");
    expect(fact(agents, "Kurvengebühren und Preisimpact")).toBe("0,0040 SOL");
    const flow = bookCard("FLOW_MOMENTUM");
    expect(flow.textContent).toContain("+0,0160 SOL");
    expect(flow.textContent).not.toContain("0,0220");
    const table = screen.getByRole("table", {
      name: "Strategiebücher im Vergleich",
    });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows.map((r) => r.querySelector("th")?.textContent)).toEqual([
      "AGENTS",
      "FLOW_MOMENTUM",
      "FIRST_SECURE_INSTANT",
    ]);
    expect(
      screen.getByText(/keine Aussage über nachhaltige Profitabilität/),
    ).toBeTruthy();
  });

  it("zeigt eine Position ohne belegten Exit als ungelöst, ohne Verkauf und Gewinn", async () => {
    const pilot = view();
    show({
      "paper-trading": catalog([pilot]),
      "paper-trading/stream-paper-pilot-03": pilot,
    });
    const first = await screen.findByRole("region", {
      name: "Buch FIRST_SECURE_INSTANT",
    });
    expect(fact(first, "Portfoliowert")).toBe(
      "Nicht belegbar: offene Position ohne belegten Exit",
    );
    expect(fact(first, "Unrealisiert")).toBe("Nicht belegbar");
    expect(fact(first, "Trefferquote")).toBe("nicht messbar");
    expect(first.textContent).not.toMatch(/\+0,\d{4} SOL/);
    const positions = screen.getByRole("table", {
      name: "Positionen aller Strategiebücher, nach Einstieg",
    });
    const row = within(positions)
      .getAllByRole("row")
      .find((r) => r.getAttribute("data-status") === "UNRESOLVED");
    expect(row).toBeTruthy();
    expect(row!.textContent).toContain("Ungelöst");
    expect(row!.textContent).toContain("kein belegter Exit");
    expect(row!.textContent).toContain("nicht belegt");
    expect(row!.textContent).not.toMatch(/\+\d/);
    expect(
      screen.getByText(
        /ab \d{2}:\d{2}:\d{2} offene Position ohne belegten Exit/,
      ),
    ).toBeTruthy();
  });

  it("macht Einstieg, Exit, Kosten, Agenten und Sicherheit je Position sichtbar", async () => {
    const pilot = view();
    const { container } = show({
      "paper-trading": catalog([pilot]),
      "paper-trading/stream-paper-pilot-03": pilot,
    });
    await screen.findByRole("region", { name: "Buch AGENTS" });
    for (const details of container.querySelectorAll("details"))
      details.open = true;
    const agents = Array.from(container.querySelectorAll("details")).find((d) =>
      d.querySelector("summary")?.textContent?.startsWith("AGENTS"),
    ) as HTMLElement;
    expect(fact(agents, "Exit-Begründung")).toBe(
      "Gewinnziel erreicht (Take Profit)",
    );
    expect(fact(agents, "Netzwerkgebühren")).toBe("0,0002 SOL");
    expect(fact(agents, "Rent (Token-Konto)")).toBe("0,0020 SOL");
    expect(fact(agents, "Kosten gesamt")).toBe("0,0080 SOL");
    expect(fact(agents, "Agenten beim Einstieg")).toContain("PULSE TRIGGERED");
    expect(fact(agents, "Sicherheit")).toContain("Sicherheit verifiziert");
    expect(fact(agents, "SENTINEL (Live-Ausführung)")).toContain(
      "MODE_NOT_EXECUTABLE",
    );
    const open = Array.from(container.querySelectorAll("details")).find((d) =>
      d.querySelector("summary")?.textContent?.startsWith("FIRST_SECURE"),
    ) as HTMLElement;
    expect(fact(open, "Kosten")).toBe("ohne belegten Exit nicht bestimmbar");
  });

  it("zeigt einen Lauf ohne Trades mit seinen Ursachen", async () => {
    const pilot = view();
    nav.query = "pilot=stream-paper-pilot-01";
    show({
      "paper-trading": catalog([pilot, NO_TRADE]),
      "paper-trading/stream-paper-pilot-01": NO_TRADE,
    });
    const causes = await screen.findByRole("region", {
      name: "Warum kein Trade",
    });
    expect(causes.textContent).toContain("Laufende: Nachrichtenlimit erreicht");
    expect(causes.textContent).toContain("Verfolgung nicht lückenlos belegt");
    expect(causes.textContent).toContain(
      "Kein zulässiger Entscheidungszeitpunkt",
    );
    expect(bookCard("FLOW_MOMENTUM").textContent).toContain(
      "Nicht Teil dieser Auswertung",
    );
    expect(screen.getByText(/In diesem Lauf kam in keinem Buch/)).toBeTruthy();
    const history = screen.getByRole("table", {
      name: "Paper-Piloten, neuester zuerst",
    });
    expect(within(history).getAllByRole("row")).toHaveLength(3);
  });

  it("wechselt den Piloten über die Adresse, ohne Läufe zu mischen", async () => {
    const pilot = view();
    show({
      "paper-trading": catalog([pilot, NO_TRADE]),
      "paper-trading/stream-paper-pilot-03": pilot,
    });
    const select = await screen.findByRole("combobox", { name: "Pilot" });
    fireEvent.change(select, { target: { value: "stream-paper-pilot-01" } });
    expect(nav.replace).toHaveBeenCalledWith(
      "/solana/paper-trading?pilot=stream-paper-pilot-01",
    );
  });

  it("hält Einzelpositionen zurück, wenn die Nachrechnung abweicht", async () => {
    const pilot = view({
      recompute: { status: "MISMATCH", differs: { FLOW_MOMENTUM: ["x"] } },
      warnings: ["BOOKS_READ_AGAIN_DIFFER_FROM_STUDY"],
      books: [
        book("AGENTS", [
          closed("AGENTS", "2026-12-18T16:19:00+00:00", 22_000_000),
        ]),
        { ...book("FLOW_MOMENTUM", null), entries: 1 },
        book("FIRST_SECURE_INSTANT", []),
      ],
    });
    show({
      "paper-trading": catalog([pilot]),
      "paper-trading/stream-paper-pilot-03": pilot,
    });
    await screen.findByText("FLOW_MOMENTUM: Einzelpositionen nicht angezeigt.");
    expect(
      screen.getAllByText(/Nachrechnung der Bücher weicht/).length,
    ).toBeGreaterThan(0);
  });

  it("zeigt einen laufenden Piloten mit Fortschritt und liest ihn erneut", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const running = view({
      id: "stream-paper-pilot-04",
      number: 4,
      books: RULES_NOT_EVALUATED,
      activity: null,
      study: null,
      status: {
        ...view().status,
        phase: "RUNNING",
        ended_at: null,
        duration_seconds: null,
        stream_end: null,
        watchdog: null,
        progress: {
          elapsed_seconds: 600,
          planned_seconds: 1800,
          remaining_seconds: 1200,
          fraction: 0.3333,
          observation_end_at: END,
          watchdog_kill_at: END,
          basis: "identity",
        },
      },
    });
    const { fetch } = show({
      "paper-trading": catalog([running, view()], ["stream-paper-pilot-04"]),
      "paper-trading/stream-paper-pilot-04": running,
    });
    const bar = await screen.findByRole("progressbar", {
      name: "Laufzeit-Fortschritt",
    });
    expect(bar.getAttribute("aria-valuenow")).toBe("33");
    expect(screen.getByText(/Noch keine Laufzahlen/)).toBeTruthy();
    const reads = () =>
      fetch.mock.calls.filter((c) =>
        String(c[0]).endsWith("paper-trading/stream-paper-pilot-04"),
      ).length;
    const before = reads();
    await vi.advanceTimersByTimeAsync(5_100);
    await waitFor(() => expect(reads()).toBeGreaterThan(before));
    readOnly(fetch);
  });

  it("zeigt den vorläufigen Zwischenstand eines laufenden Piloten", async () => {
    const open: Position = {
      ...closed("AGENTS", "2026-12-18T16:19:00+00:00", 0),
      status: "OPEN",
      exit: null,
      result: null,
      costs: null,
      unresolved: {
        reason: "EXIT_PENDING_RUN_ONGOING",
        last_quoted_state_at: null,
        note: "the run is still following this curve",
      },
    };
    const running = view({
      id: "stream-paper-pilot-05",
      number: 5,
      recompute: { status: "LIVE" },
      books: [
        {
          ...book("AGENTS", [open]),
          unresolved_positions: 0,
          open_positions: 1,
          portfolio_value_lamports: null,
          portfolio_basis: "NOT_PROVABLE_OPEN_POSITION_EXIT_PENDING",
        },
        book("FLOW_MOMENTUM", []),
        book("FIRST_SECURE_INSTANT", []),
      ],
      status: {
        ...view().status,
        phase: "RUNNING",
        ended_at: null,
        duration_seconds: null,
        stream_end: null,
        progress: {
          elapsed_seconds: 600,
          planned_seconds: 1800,
          remaining_seconds: 1200,
          fraction: 0.3333,
          observation_end_at: END,
          watchdog_kill_at: END,
          basis: "identity",
        },
      },
      live: {
        phase: "RUNNING",
        as_of: "2026-12-18T16:10:00+00:00",
        written_at: "2026-12-18T16:10:00+00:00",
        interval_seconds: 5,
        rows: 321,
        flushes: 120,
        journal_dropped: 0,
        feed_started_at: START,
        feed_run_seconds: 1800,
        problem: null,
        provisional: true,
        final_only: ["replay", "study"],
        counters: "AS_WRITTEN_BY_THE_RUNNER",
        age_seconds: 4,
        stale: false,
        stale_after_seconds: 30,
      },
    });
    show({
      "paper-trading": catalog([running], ["stream-paper-pilot-05"]),
      "paper-trading/stream-paper-pilot-05": running,
    });
    const note = await screen.findByRole("status", { name: "Zwischenstand" });
    expect(note.textContent).toMatch(/Vorläufiger Zwischenstand/);
    expect(note.textContent).toMatch(/vor 4 s geschrieben/);
    expect(note.textContent).toMatch(/erst nach Laufende/);
    expect(screen.getByText("Offen – Exit ausstehend")).toBeTruthy();
    expect(
      screen.getAllByText(
        /Nicht belegbar: offene Position, Exit noch ausstehend/,
      ).length,
    ).toBeGreaterThan(0);
  });

  it("zeigt einen veralteten oder unlesbaren Zwischenstand offen", async () => {
    const base = view({
      id: "stream-paper-pilot-05",
      number: 5,
      status: { ...view().status, phase: "RUNNING", ended_at: null },
    });
    const live = {
      phase: "RUNNING" as const,
      as_of: START,
      written_at: START,
      interval_seconds: 5,
      rows: 1,
      flushes: 1,
      journal_dropped: 0,
      feed_started_at: START,
      feed_run_seconds: 1800,
      problem: null,
      provisional: true as const,
      final_only: [],
      age_seconds: 300,
      stale: true,
    };
    show({
      "paper-trading": catalog([base], ["stream-paper-pilot-05"]),
      "paper-trading/stream-paper-pilot-05": { ...base, live },
    });
    expect(
      (await screen.findByRole("status", { name: "Zwischenstand" }))
        .textContent,
    ).toMatch(/Zwischenstand veraltet/);
    cleanup();
    show({
      "paper-trading": catalog([base], ["stream-paper-pilot-05"]),
      "paper-trading/stream-paper-pilot-05": {
        ...base,
        live: { ...live, stale: false, problem: "JOURNAL_ROWS_DIFFER" },
      },
    });
    expect(
      (await screen.findByRole("status", { name: "Zwischenstand" }))
        .textContent,
    ).toMatch(/nicht lesbar.*keine Ersatzwerte/);
  });

  it("kennzeichnet veraltete Laufdaten", async () => {
    const stale = view({
      warnings: ["RUN_STATE_STALE_NO_END_RECORDED"],
      status: { ...view().status, phase: "STALE", ended_at: null },
    });
    show({
      "paper-trading": catalog([stale]),
      "paper-trading/stream-paper-pilot-03": stale,
    });
    expect(
      (await screen.findAllByText(/Unklar – kein Abschluss aufgezeichnet/))
        .length,
    ).toBeGreaterThan(0);
    expect(
      await screen.findByText(
        "Veraltet: Lauf über seine Frist hinaus ohne aufgezeichnetes Ende",
      ),
    ).toBeTruthy();
  });

  it("zeigt bei unlesbarer Schnittstelle keine Ersatzwerte", async () => {
    show({}, { "paper-trading": 502 });
    await screen.findByText("Paper-Piloten konnte nicht gelesen werden.");
    expect(screen.queryByRole("region", { name: /Buch / })).toBeNull();
    expect(document.body.textContent).not.toMatch(/\d,\d{4} SOL/);
  });

  it("bietet nichts an, das handelt, freigibt oder startet", async () => {
    const pilot = view();
    const { container, fetch } = show({
      "paper-trading": catalog([pilot]),
      "paper-trading/stream-paper-pilot-03": pilot,
    });
    await screen.findByRole("region", { name: "Buch AGENTS" });
    const area = container.querySelector(".ck") as HTMLElement;
    const buttons = within(area).getAllByRole("button");
    expect(buttons.map((b) => b.textContent?.trim())).toEqual(["Neu laden"]);
    expect(container.querySelectorAll("form")).toHaveLength(0);
    for (const link of within(area).getAllByRole("link"))
      expect(link.getAttribute("href")).toMatch(/^(#|\/solana|\/$)/);
    expect(container.textContent).toContain("trade_release NOT_GRANTED");
    readOnly(fetch);
  });
});

const RULES_NOT_EVALUATED: MissingBook[] = (
  ["AGENTS", "FLOW_MOMENTUM", "FIRST_SECURE_INSTANT"] as const
).map((rule) => ({ rule, available: false, reason: "NOT_EVALUATED" }));
