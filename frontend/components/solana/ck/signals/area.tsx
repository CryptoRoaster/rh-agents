"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { RotateCcw, Search, X } from "lucide-react";
import { num, short } from "@/lib/cockpit";
import {
  CHECKS,
  CLASSES,
  COLUMN,
  COLUMNS,
  FILTER_KEYS,
  filtersOf,
  PHASES,
  PRIORITY,
  QUALITY,
  REJECTIONS,
  SAMPLE,
  SECURITY,
  signalPath,
  signalQuery,
  since,
  SPANS,
  STAGES,
  stamp,
  STATES,
  STRATEGIES,
  STRATEGY,
  TABS,
  VIEWS,
  type Answer,
  type Overview,
  type Page,
  type Pipeline,
  type Radar,
  type Rejected,
  type View,
} from "@/lib/signals";
import { Segments } from "../strategy/parts";
import { SignalPanel } from "./detail";
import { PipelineView, SignalTable } from "./list";
import { MethodView } from "./method";
import {
  ColumnMark,
  Kept,
  Select,
  useLive,
  useWatchlist,
  type Nav,
} from "./parts";
import { PerformanceView } from "./performance";
import { RadarView } from "./radar";
import { RejectedView } from "./rejected";

// Signal Intelligence: what was observed, why it was refused or kept, and what
// it would have earned. The whole page state is the URL. It reads stored
// records only: no provider call, no computation started, no trade release.

const PAGE = 25;
const SORTS =
  /^(signal_at|priority|score|groups|expected|expected_low|valid_until|symbol|strategy|state|security)$/;

export function useNav(): Nav {
  const params = useSearchParams();
  const pathname = usePathname();
  const router = useRouter();
  const text = params.toString();
  const set = useCallback(
    (values: Record<string, string>, push = false) => {
      const query = new URLSearchParams(text);
      for (const [key, value] of Object.entries(values))
        if (value) query.set(key, value);
        else query.delete(key);
      // Another selection or view starts on its first page.
      if (
        !("seite" in values) &&
        Object.keys(values).some(
          (key) => key === "ansicht" || FILTER_KEYS.includes(key),
        )
      )
        query.delete("seite");
      const next = query.toString();
      const href = next ? `${pathname}?${next}` : pathname;
      if (push) router.push(href, { scroll: false });
      else router.replace(href, { scroll: false });
    },
    [text, pathname, router],
  );
  return useMemo(() => {
    const query = new URLSearchParams(text);
    const signal = query.get("signal") ?? "";
    const page = Number(query.get("seite") ?? "1");
    const sort = query.get("sort") ?? "";
    return {
      filters: filtersOf(query),
      view: VIEWS.find(([key]) => key === query.get("ansicht"))?.[0] ?? "radar",
      open: /^[0-9a-f]{64}$/.test(signal) ? signal : null,
      tab: TABS.find(([key]) => key === query.get("reiter"))?.[0] ?? "overview",
      picked: query.get("punkt"),
      sort: SORTS.test(sort) ? sort : "signal_at",
      descending: query.get("richtung") !== "auf",
      page: Number.isInteger(page) && page > 0 && page < 40_000 ? page : 1,
      get: (key: string) => query.get(key) ?? "",
      set,
    };
  }, [text, set]);
}

// The clock of the page, ticking once a minute; null until it is mounted, so the
// server and the browser render the same.
function useNow(): number | null {
  const [now, setNow] = useState<number | null>(null);
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(id);
  }, []);
  return now;
}

export function SignalIntelligence() {
  const nav = useNav();
  const now = useNow();
  const overview = useLive<Answer<Overview>>(signalPath(""));
  // Without a store there is one message, not one per view; the rules can still
  // be read.
  const empty = overview.state === "ready" && !overview.data.available;
  return (
    <div className="sr si">
      <header className="sr-head">
        <div>
          <h1>Signal Intelligence</h1>
          <p>
            Solana · Beobachten, prüfen, dokumentieren, später nachrechnen ·
            Keine Handelsfreigabe
          </p>
        </div>
        <Segments
          label="Ansicht"
          options={VIEWS}
          value={nav.view}
          onChange={(view: View) =>
            nav.set(
              {
                ansicht: view === "radar" ? "" : view,
                // What only one view offers does not act unseen in another.
                ...(view === "rejected"
                  ? { column: "", state: "" }
                  : { rejection: "", reason: "" }),
              },
              true,
            )
          }
        />
      </header>
      <Kept<Overview> polled={overview} what="Übersicht">
        {(data) => (
          <Cards data={data} nav={nav} now={now ?? Date.parse(data.now)} />
        )}
      </Kept>
      {empty && nav.view !== "method" ? null : nav.view === "performance" ? (
        <PerformanceView nav={nav} />
      ) : nav.view === "method" ? (
        <MethodView nav={nav} />
      ) : (
        <>
          <FilterBar nav={nav} />
          {now === null ? null : <Signals nav={nav} now={now} />}
        </>
      )}
      {nav.open ? (
        <SignalPanel key={nav.open} signal={nav.open} nav={nav} />
      ) : null}
    </div>
  );
}

// A to C were frozen by Strategy Research and are followed there; D and E are new
// here and only signals recorded after their own freeze count for them.
function forwardText(data: Overview): string {
  const ids = STRATEGIES.filter((id) => data.stages[id]);
  const words: Record<string, string> = {
    FORWARD_TESTING: "läuft",
    INSUFFICIENT_DATA: "ohne ausreichende Daten",
  };
  const parts = Object.keys(STAGES).flatMap((stage) => {
    const own = ids.filter((id) => data.stages[id].stage === stage);
    return own.length
      ? [`${own.join(", ")} ${words[stage] ?? STAGES[stage]}`]
      : [];
  });
  return parts.join(" · ") || "nicht begonnen";
}

const day = (at: string | null) => stamp(at).slice(0, 10);

// A to C are judged on what came after their own freeze; D and E have none before
// the permanent recording is released.
function researchText(data: Overview): string {
  const starts = new Map<string, string[]>();
  for (const id of STRATEGIES) {
    const at = data.stages[id]?.frozen_at;
    const text = at ? `seit ${day(at)}` : "nicht begonnen";
    starts.set(text, [...(starts.get(text) ?? []), id]);
  }
  return [...starts]
    .map(([text, ids]) => `${ids.join(", ")} ${text}`)
    .join(" · ");
}

function paperText(states: Record<string, number>): string {
  const n = (key: string) => states[key] ?? 0;
  const all =
    n("PAPER_SIGNAL") + n("PAPER_OPEN") + n("PAPER_CLOSED") + n("UNRESOLVED");
  return all === 0
    ? "keine Position"
    : `${num(n("PAPER_OPEN"))} offen, ${num(n("PAPER_CLOSED"))} beendet, ${num(n("UNRESOLVED"))} ungeklärt`;
}

function Cards({ data, nav, now }: { data: Overview; nav: Nav; now: number }) {
  const count = Object.fromEntries(data.columns.map((x) => [x.key, x.count]));
  const choose = (values: Record<string, string>) => {
    const on = Object.entries(values).every(
      ([k, v]) => (nav.filters[k] ?? "") === v,
    );
    const cleared: Record<string, string> = {
      column: "",
      state: "",
      rejection: "",
      reason: "",
    };
    const view: Record<string, string> =
      nav.view === "radar" || nav.view === "pipeline" ? {} : { ansicht: "" };
    nav.set({ ...cleared, ...(on ? {} : values), ...view });
  };
  const extra: [string, string][] = [
    ["REJECTED", "Abgelehnt"],
    ["EXPIRED", "Abgelaufen"],
    ["UNRESOLVED", "Ungelöst"],
  ];
  const running = data.service.state === "RUNNING";
  return (
    <>
      <div className="si-kpis" role="group" aria-label="Signale nach Zustand">
        {COLUMNS.filter((id) => id !== "REJECTED").map((id) => (
          <button
            key={id}
            type="button"
            className="si-kpi"
            data-column={id}
            aria-pressed={nav.filters.column === id}
            onClick={() => choose({ column: id })}
          >
            <span>
              <ColumnMark id={id} /> {COLUMN[id].name}
            </span>
            <b>{num(count[id] ?? 0)}</b>
            <small>{COLUMN[id].hint}</small>
          </button>
        ))}
      </div>
      <div className="sr-box si-status">
        <div className="si-chips" role="group" aria-label="Weitere Zustände">
          {extra.map(([state, text]) => (
            <button
              key={state}
              type="button"
              aria-pressed={nav.filters.state === state}
              onClick={() => choose({ state })}
            >
              {text} <b>{num(data.states[state] ?? 0)}</b>
            </button>
          ))}
        </div>
        <dl>
          <div>
            <dt>Historischer Bestand</dt>
            <dd>
              {num(data.total)} Signale
              {data.period.from
                ? `, ${day(data.period.from)} bis ${day(data.period.until)}`
                : ""}
            </dd>
          </div>
          <div>
            <dt>Laufende Beobachtung</dt>
            <dd data-tone={running ? "up" : undefined}>{data.service.name}</dd>
          </div>
          <div>
            <dt>Forschungszeitraum</dt>
            <dd>{researchText(data)}</dd>
          </div>
          <div>
            <dt>Paper-Simulation</dt>
            <dd>{paperText(data.states)}</dd>
          </div>
          <div>
            <dt>Vorwärtsprüfung</dt>
            <dd>{forwardText(data)}</dd>
          </div>
          <div>
            <dt>Letzte Berechnung</dt>
            <dd>{stamp(data.last_run?.finished_at)}</dd>
          </div>
          <div>
            <dt>Neuester Trade beim letzten Lauf</dt>
            <dd>
              {data.source?.trade
                ? `vor ${since(data.source.trade, now)}`
                : "unbekannt"}
              {data.source?.stale ? " · nicht aktuell" : ""}
            </dd>
          </div>
          <div>
            <dt>Regelversion</dt>
            <dd className="sr-mono">{data.rules_version}</dd>
          </div>
        </dl>
        <p className="sr-muted">
          {data.total > 0 && (data.by.mode?.RECONSTRUCTED ?? 0) === data.total
            ? "Alle Signale sind nachträglich aus aufgezeichneten Daten berechnet (Forschung). "
            : ""}
          {(count.SIGNAL ?? 0) + (count.OPEN ?? 0) + (count.CLOSED ?? 0) === 0
            ? "Kein Signal hat alle Pflichtprüfungen bestanden. "
            : ""}
          {data.fixtures > 0
            ? `${num(data.fixtures)} davon sind Testdaten. `
            : ""}
          Paper-Ergebnisse sind Rechnungen, keine Trades.
        </p>
      </div>
    </>
  );
}

// Filters without an always visible control: whatever acts is also shown.
const HIDDEN: Record<string, [string, Record<string, string>?]> = {
  column: [
    "Zustand",
    Object.fromEntries(COLUMNS.map((id) => [id, COLUMN[id].name])),
  ],
  state: ["Zustand", STATES],
  phase: ["Marktphase", PHASES],
  market_class: ["Marktklasse", CLASSES],
  quality: ["Datenqualität", QUALITY],
  sample: ["Datenreihe", SAMPLE],
  stage: ["Validierung", STAGES],
  rejection: ["Einordnung", REJECTIONS],
  reason: ["Prüfung nicht bestanden", CHECKS],
  wallet: ["Wallet"],
};

function FilterBar({ nav }: { nav: Nav }) {
  const watched = useWatchlist();
  const { filters } = nav;
  const query = filters.q ?? "";
  const [text, setText] = useState(query);
  const [seen, setSeen] = useState(query);
  const [sent, setSent] = useState<string | null>(null);
  if (query !== seen) {
    setSeen(query);
    // Our own search arrived: what was typed since then stays. Any other change
    // (a link, the back button) is shown.
    if (query === sent) setSent(null);
    else setText(query);
  }
  const { set } = nav;
  useEffect(() => {
    const wanted = text.trim();
    if (wanted === seen || wanted === sent) return;
    const id = setTimeout(() => {
      setSent(wanted);
      set({ q: wanted });
    }, 300);
    return () => clearTimeout(id);
  }, [text, seen, sent, set]);
  // The rejected view is one column already: a chosen state does not act there.
  const fixed = nav.view === "rejected";
  const active = FILTER_KEYS.filter(
    (key) => filters[key] && !(fixed && key === "column"),
  );
  const hidden = active.filter((key) => HIDDEN[key]);
  const select = (key: string) => (value: string) => set({ [key]: value });
  return (
    <div
      className="sr-box si-filterbar"
      role="search"
      aria-label="Signale filtern"
    >
      <label className="si-search">
        <Search size={15} aria-hidden="true" />
        <input
          type="search"
          value={text}
          maxLength={60}
          placeholder="Token oder Mint suchen"
          aria-label="Token oder Mint suchen"
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <Select
        label="Strategie"
        all="Alle"
        value={filters.strategy ?? ""}
        options={Object.fromEntries(
          STRATEGIES.map((id) => [id, `${id} ${STRATEGY[id].name}`]),
        )}
        onChange={select("strategy")}
      />
      <Select
        label="Zeitraum"
        all="Gesamt"
        value={filters.span ?? ""}
        options={SPANS}
        onChange={select("span")}
      />
      <Select
        label="Sicherheit"
        all="Alle"
        value={filters.security ?? ""}
        options={SECURITY}
        onChange={select("security")}
      />
      <Select
        label="Priorität"
        all="Alle"
        value={filters.priority ?? ""}
        options={PRIORITY}
        onChange={select("priority")}
      />
      <button
        type="button"
        aria-pressed={filters.watched === "1"}
        onClick={() => set({ watched: filters.watched ? "" : "1" })}
      >
        Merkliste ({watched.length})
      </button>
      <details>
        <summary>Weitere Filter</summary>
        <div>
          {fixed ? null : (
            <Select
              label="Zustand"
              all="Alle"
              value={filters.column ?? ""}
              options={Object.fromEntries(
                COLUMNS.map((id) => [id, COLUMN[id].name]),
              )}
              onChange={select("column")}
            />
          )}
          <Select
            label="Marktphase"
            all="Alle"
            value={filters.phase ?? ""}
            options={PHASES}
            onChange={select("phase")}
          />
          <Select
            label="Marktklasse"
            all="Alle"
            value={filters.market_class ?? ""}
            options={CLASSES}
            onChange={select("market_class")}
          />
          <Select
            label="Datenqualität"
            all="Alle"
            value={filters.quality ?? ""}
            options={QUALITY}
            onChange={select("quality")}
          />
          <Select
            label="Datenreihe"
            all="Alle"
            value={filters.sample ?? ""}
            options={SAMPLE}
            onChange={select("sample")}
          />
          <Select
            label="Validierung"
            all="Alle"
            value={filters.stage ?? ""}
            options={STAGES}
            onChange={select("stage")}
          />
        </div>
      </details>
      {active.length > 0 ? (
        <button
          type="button"
          className="sr-link"
          onClick={() =>
            set(Object.fromEntries(active.map((key) => [key, ""])))
          }
        >
          <RotateCcw size={13} aria-hidden="true" /> Zurücksetzen (
          {active.length})
        </button>
      ) : null}
      {hidden.length > 0 ? (
        <div className="si-chips" role="group" aria-label="Aktive Filter">
          {hidden.map((key) => (
            <button
              key={key}
              type="button"
              aria-label={`Filter ${HIDDEN[key][0]} entfernen`}
              title={filters[key]}
              onClick={() => set({ [key]: "" })}
            >
              {HIDDEN[key][0]}:{" "}
              {HIDDEN[key][1]?.[filters[key]] ?? short(filters[key])}{" "}
              <X size={12} aria-hidden="true" />
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

function Signals({ nav, now }: { nav: Nav; now: number }) {
  const watched = useWatchlist();
  if (nav.filters.watched && watched.length === 0)
    return (
      <div className="ck-state" role="status">
        <strong>Die Merkliste ist leer.</strong> Der Stern neben einem Token
        merkt ihn in diesem Browser. Das löst keine Abfrage bei einem Anbieter
        aus.
      </div>
    );
  if (nav.view === "pipeline")
    return <PipelinePart nav={nav} now={now} watched={watched} />;
  if (nav.view === "rejected")
    return <RejectedPart nav={nav} now={now} watched={watched} />;
  return <RadarPart nav={nav} now={now} watched={watched} />;
}

type PartProps = { nav: Nav; now: number; watched: string[] };
// The question without its moment, see Kept.
const asked = (nav: Nav, watched: string[]) =>
  signalQuery(nav.filters, watched, 0, {
    ...paged(nav),
    sort: nav.sort,
    descending: String(nav.descending),
  });
const paged = (nav: Nav) => ({
  limit: String(PAGE),
  offset: String((nav.page - 1) * PAGE),
});

function RadarPart({ nav, now, watched }: PartProps) {
  const radar = useLive<Answer<Radar>>(
    signalPath("radar", signalQuery(nav.filters, watched, now)),
  );
  const list = useLive<Answer<Page>>(
    signalPath(
      "signals",
      signalQuery(nav.filters, watched, now, {
        ...paged(nav),
        sort: nav.sort,
        descending: String(nav.descending),
      }),
    ),
  );
  return (
    <>
      <Kept<Radar> polled={radar} what="Radar" of={asked(nav, watched)}>
        {(data) => <RadarView data={data} nav={nav} now={now} />}
      </Kept>
      <Kept<Page> polled={list} what="Signaltabelle" of={asked(nav, watched)}>
        {(data) => <SignalTable data={data} nav={nav} now={now} />}
      </Kept>
    </>
  );
}

function PipelinePart({ nav, now, watched }: PartProps) {
  const polled = useLive<Answer<Pipeline>>(
    signalPath("pipeline", signalQuery(nav.filters, watched, now)),
  );
  return (
    <Kept<Pipeline> polled={polled} what="Pipeline" of={asked(nav, watched)}>
      {(data) => <PipelineView data={data} nav={nav} now={now} />}
    </Kept>
  );
}

function RejectedPart({ nav, now, watched }: PartProps) {
  const polled = useLive<Answer<Rejected>>(
    signalPath(
      "rejected",
      // This view is one column already; a chosen state would only empty it.
      signalQuery({ ...nav.filters, column: "" }, watched, now, paged(nav)),
    ),
  );
  return (
    <Kept<Rejected>
      polled={polled}
      what="Abgelehnte Signale"
      of={asked(nav, watched)}
    >
      {(data) => <RejectedView data={data} nav={nav} />}
    </Kept>
  );
}
