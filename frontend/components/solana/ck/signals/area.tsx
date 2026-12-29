"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { RotateCcw, Search } from "lucide-react";
import { num } from "@/lib/cockpit";
import {
  CLASSES,
  COLUMN,
  COLUMNS,
  FILTER_KEYS,
  filtersOf,
  PHASES,
  PRIORITY,
  QUALITY,
  SAMPLE,
  SECURITY,
  signalPath,
  signalQuery,
  since,
  SPANS,
  stamp,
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
import { useCockpit, useRead } from "../shell";
import { usePoll } from "../../use-poll";
import { Segments } from "../strategy/parts";
import { SignalPanel } from "./detail";
import { PipelineView, SignalTable } from "./list";
import { MethodView } from "./method";
import { ColumnMark, Kept, Select, useWatchlist, type Nav } from "./parts";
import { PerformanceView } from "./performance";
import { RadarView } from "./radar";
import { RejectedView } from "./rejected";

// Signal Intelligence: what was observed, why it was refused or kept, and what
// it would have earned. The whole page state is the URL. It reads stored
// records only: no provider call, no computation started, no trade release.

const PAGE = 25;
const SORTS =
  /^(signal_at|priority|score|groups|expected|expected_low|valid_until|symbol|strategy|state|security)$/;

function useNav(): Nav {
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
      // Another selection starts on its first page.
      if (Object.keys(values).some((key) => FILTER_KEYS.includes(key)))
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
  const { version } = useCockpit();
  const overview = usePoll<Answer<Overview>>(signalPath(""), 60_000, version);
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
            nav.set({ ansicht: view === "radar" ? "" : view }, true)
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
  const running = ids.filter(
    (id) => data.stages[id].stage === "FORWARD_TESTING",
  );
  const waiting = ids.filter(
    (id) => data.stages[id].stage === "INSUFFICIENT_DATA",
  );
  const parts = [
    running.length ? `${running.join(", ")} läuft` : "",
    waiting.length ? `${waiting.join(", ")} ohne ausreichende Daten` : "",
  ].filter(Boolean);
  return parts.join(" · ") || "nicht begonnen";
}

function Cards({ data, nav, now }: { data: Overview; nav: Nav; now: number }) {
  const count = Object.fromEntries(data.columns.map((x) => [x.key, x.count]));
  const choose = (values: Record<string, string>) => {
    const on = Object.entries(values).every(
      ([k, v]) => (nav.filters[k] ?? "") === v,
    );
    const cleared: Record<string, string> = { column: "", state: "" };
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
            <dt>Laufende Erfassung</dt>
            <dd data-tone={running ? "up" : undefined}>{data.service.name}</dd>
          </div>
          <div>
            <dt>Letzte Berechnung</dt>
            <dd>{stamp(data.last_run?.finished_at)}</dd>
          </div>
          <div>
            <dt>Neuester Trade der Quelle</dt>
            <dd>
              {data.source?.trade
                ? `vor ${since(data.source.trade, now)}`
                : "unbekannt"}
              {data.source?.stale ? " · nicht aktuell" : ""}
            </dd>
          </div>
          <div>
            <dt>Bestand</dt>
            <dd>
              {num(data.total)} Signale
              {data.period.from
                ? `, ${stamp(data.period.from).slice(0, 10)} bis ${stamp(data.period.until).slice(0, 10)}`
                : ""}
            </dd>
          </div>
          <div>
            <dt>Vorwärtsprüfung</dt>
            <dd>{forwardText(data)}</dd>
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

function FilterBar({ nav }: { nav: Nav }) {
  const watched = useWatchlist();
  const { filters } = nav;
  const [text, setText] = useState(filters.q ?? "");
  const [seen, setSeen] = useState(filters.q ?? "");
  if ((filters.q ?? "") !== seen) {
    // The search changed elsewhere (a link, the back button): show that one.
    setSeen(filters.q ?? "");
    setText(filters.q ?? "");
  }
  const { set } = nav;
  useEffect(() => {
    const wanted = text.trim();
    if (wanted === seen) return;
    const id = setTimeout(() => set({ q: wanted }), 300);
    return () => clearTimeout(id);
  }, [text, seen, set]);
  const active = FILTER_KEYS.filter((key) => filters[key]);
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
          maxLength={44}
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
          <Select
            label="Zustand"
            all="Alle"
            value={filters.column ?? ""}
            options={Object.fromEntries(
              COLUMNS.map((id) => [id, COLUMN[id].name]),
            )}
            onChange={select("column")}
          />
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
      {filters.wallet ? (
        <p className="sr-muted sr-break">
          Nur Signale mit Wallet {filters.wallet}
        </p>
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
const paged = (nav: Nav) => ({
  limit: String(PAGE),
  offset: String((nav.page - 1) * PAGE),
});

function RadarPart({ nav, now, watched }: PartProps) {
  const radar = useRead<Answer<Radar>>(
    signalPath("radar", signalQuery(nav.filters, watched, now)),
  );
  const list = useRead<Answer<Page>>(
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
      <Kept<Radar> polled={radar} what="Radar">
        {(data) => <RadarView data={data} nav={nav} now={now} />}
      </Kept>
      <Kept<Page> polled={list} what="Signaltabelle">
        {(data) => <SignalTable data={data} nav={nav} now={now} />}
      </Kept>
    </>
  );
}

function PipelinePart({ nav, now, watched }: PartProps) {
  const polled = useRead<Answer<Pipeline>>(
    signalPath("pipeline", signalQuery(nav.filters, watched, now)),
  );
  return (
    <Kept<Pipeline> polled={polled} what="Pipeline">
      {(data) => <PipelineView data={data} nav={nav} now={now} />}
    </Kept>
  );
}

function RejectedPart({ nav, now, watched }: PartProps) {
  const polled = useRead<Answer<Rejected>>(
    signalPath(
      "rejected",
      // This view is one column already; a chosen state would only empty it.
      signalQuery({ ...nav.filters, column: "" }, watched, now, paged(nav)),
    ),
  );
  return (
    <Kept<Rejected> polled={polled} what="Abgelehnte Signale">
      {(data) => <RejectedView data={data} nav={nav} />}
    </Kept>
  );
}
