"use client";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  ArrowUpRight,
  Clock,
  Info,
  Layers,
  Star,
  type LucideIcon,
} from "lucide-react";
import {
  ago,
  count,
  isAddress,
  marketPath,
  moment,
  PAGE,
  queryOf,
  SORTS,
  word,
  type Basis,
  type MarketMapData,
  type Overview,
  type Query,
  type Screener,
  type Unit,
} from "@/lib/market";
import { duration } from "@/lib/cockpit";
import { SignalMarketTable } from "../hub/signal-markets";
import { Metric, Segments } from "../strategy/parts";
import { TABS, TokenPanel, type Tab } from "./detail";
import { MapFacts, MarketMap, type Colouring } from "./map";
import { MethodPanel, VIEWS, type View } from "./method";
import {
  Liquidity,
  Live,
  Score,
  TokenBadge,
  TokenName,
  useWatchlist,
} from "./parts";
import { Filters, QuickFilters, Rows, useColumns } from "./screener";
import { useKept } from "./use-kept";

// Market Intelligence: older, liquid, steadily traded tokens beside the fresh launches.
// The URL holds filters, order, page and the open token. The page reads stored results;
// it starts no computation and no provider call, and it is no trade release.

type Ready = Extract<Overview, { available: true }>;

export interface MarketNavigation {
  query: Query;
  sort: string;
  descending: boolean;
  offset: number;
  tab: Tab;
  href: string;
  columns: [string[], (key: string) => void];
  resets: number; // counts "Zurücksetzen": a search being typed ends with it
  filter: (values: Record<string, string>) => void;
  search: (text: string) => void;
  reset: () => void;
  sortBy: (key: string, descending: boolean) => void;
  page: (offset: number) => void;
  openToken: (mint: string) => void;
  openTab: (tab: Tab) => void;
  openView: (view: View) => void;
  close: () => void;
}

const VIEW_KEYS = ["karte", "einheit", "bezug"]; // how it is drawn, not what is chosen
const PANEL_KEYS = ["token", "reiter", "ansicht"];

function useMarketNavigation() {
  const params = useSearchParams();
  const pathname = usePathname();
  const router = useRouter();
  const text = params.toString();
  const columns = useColumns();
  const [resets, setResets] = useState(0);
  // A delayed search must build on the address as it is then, not as it was typed.
  const latest = useRef(text);
  useEffect(() => {
    latest.current = text;
  }, [text]);
  const opened = useRef(false); // the open panel has a history entry of its own
  const go = useCallback(
    (change: (query: URLSearchParams) => void, push = false) => {
      const query = new URLSearchParams(latest.current);
      change(query);
      const next = query.toString();
      latest.current = next;
      const href = next ? `${pathname}?${next}` : pathname;
      if (push) router.push(href, { scroll: false });
      else router.replace(href, { scroll: false });
    },
    [pathname, router],
  );
  const set = useCallback(
    (values: Record<string, string>, push = false) =>
      go((query) => {
        for (const [key, value] of Object.entries(values))
          if (value) query.set(key, value);
          else query.delete(key);
      }, push),
    [go],
  );
  const read = useMemo(() => {
    const query = new URLSearchParams(text);
    const sort = query.get("sort") ?? "";
    const page = Number(query.get("seite") ?? "1");
    const mint = query.get("token") ?? "";
    return {
      query: queryOf(query),
      sort: sort in SORTS ? sort : "score",
      descending: query.get("richtung") !== "auf",
      offset:
        Number.isInteger(page) && page > 1 && page < 40_000
          ? (page - 1) * PAGE
          : 0,
      token: isAddress(mint) ? mint : null,
      tab: TABS.find(([key]) => key === query.get("reiter"))?.[0] ?? "markt",
      view: VIEWS.find(([key]) => key === query.get("ansicht"))?.[0] ?? null,
      colouring: (query.get("karte") === "pruefung"
        ? "check"
        : "age") as Colouring,
      unit: query.get("einheit"),
      basis: query.get("bezug"),
      stock: query.get("bestand") === "signale" ? "signale" : "",
    } as const;
  }, [text]);
  const nav: MarketNavigation = {
    ...read,
    href: text ? `${pathname}?${text}` : pathname,
    columns,
    resets,
    // Each choice is a step "Zurück" undoes; typing and tabs are not.
    filter: (values) => set({ ...values, seite: "" }, true),
    search: (value) => set({ q: value, seite: "" }),
    reset: () => {
      setResets((n) => n + 1);
      go((query) => {
        for (const key of [...query.keys()])
          if (![...VIEW_KEYS, "sort", "richtung"].includes(key))
            query.delete(key);
      }, true);
    },
    sortBy: (key, descending) =>
      set(
        {
          sort: key === "score" ? "" : key,
          richtung: descending ? "" : "auf",
          seite: "",
        },
        true,
      ),
    page: (offset) =>
      set({ seite: offset ? String(Math.floor(offset / PAGE) + 1) : "" }, true),
    openToken: (mint) => {
      opened.current = true;
      set({ token: mint, reiter: "", ansicht: "" }, true);
    },
    openTab: (tab) => set({ reiter: tab === "markt" ? "" : tab }),
    openView: (view) => {
      if (!read.view) opened.current = true;
      set({ ansicht: view, token: "", reiter: "" }, !read.view);
    },
    close: () => {
      if (opened.current) {
        opened.current = false;
        router.back();
      } else go((query) => PANEL_KEYS.forEach((key) => query.delete(key)));
    },
  };
  return { nav, set, ...read };
}

export function MarketIntelligence() {
  const { nav, set, query, sort, descending, offset, ...view } =
    useMarketNavigation();
  const watchlist = useWatchlist();
  const overview = useKept<Overview>("market-intelligence", 30_000);
  // Without a proven USD reference the dollar map is empty by nature: the page then
  // starts with SOL and says so. The reader's own choice always wins.
  const known = overview.kept?.available ? overview.kept : null;
  const settled = known !== null || overview.polled.state === "error";
  const dollarsKnown = Number(known?.summary?.liquidity_known ?? 0) > 0;
  const unpriced = known !== null && !dollarsKnown;
  const unit: Unit =
    view.unit === "usd" || view.unit === "sol"
      ? view.unit
      : dollarsKnown
        ? "usd"
        : "sol";
  const watching = known?.capture.state === "ACTIVE" && dollarsKnown;
  const basis: Basis =
    view.basis === "now" || view.basis === "seen"
      ? view.basis
      : watching
        ? "now"
        : "seen";
  const map = useKept<MarketMapData>(
    settled ? marketPath("map", query, watchlist, { unit, basis }) : null,
    60_000,
  );
  const rows = useKept<Screener>(
    marketPath("markets", query, watchlist, {
      market_sort: sort,
      order: descending ? "desc" : "asc",
      offset: String(offset),
      limit: String(PAGE),
    }),
    60_000,
  );
  const compared = Number(known?.summary?.compared ?? NaN);
  return (
    <div className="sr mi">
      <header className="sr-head">
        <div>
          <h1>Market Intelligence</h1>
          <p>Solana · Liquidität, Handelsaktivität und Wallets im Vergleich</p>
        </div>
        <div className="mi-actions">
          <button type="button" onClick={() => nav.openView("segmente")}>
            Strategien je Marktklasse
          </button>
          <button type="button" onClick={() => nav.openView("methodik")}>
            <Info size={15} aria-hidden="true" /> Bewertungsmodell
          </button>
        </div>
      </header>
      <Live {...overview} what="Marktübersicht">
        {(data) => (
          <>
            <Cards
              data={data}
              nav={nav}
              quick={query.quick}
              watched={watchlist.length}
            />
            <Status data={data} nav={nav} />
          </>
        )}
      </Live>
      <div className="mi-pair">
        <section className="sr-box" aria-labelledby="mi-map-title">
          <header>
            <div>
              <h2 id="mi-map-title">Marktkarte</h2>
              <small>
                Aktive 5-Minuten-Intervalle{" "}
                {basis === "now"
                  ? "der letzten Stunde"
                  : "der zuletzt beobachteten Stunde"}{" "}
                nach Liquidität in {unit === "usd" ? "USD" : "SOL"}
              </small>
            </div>
            <Segments
              label="Farbe der Karte"
              options={
                [
                  ["age", "Alter"],
                  ["check", "Prüfung"],
                ] as const
              }
              value={view.colouring}
              onChange={(value) =>
                set({ karte: value === "check" ? "pruefung" : "" })
              }
            />
          </header>
          <div className="mi-bar">
            <Segments
              label="Zeitbezug der Karte"
              options={
                [
                  ["now", "Aktuell"],
                  ["seen", "Zuletzt beobachtet"],
                ] as const
              }
              value={basis}
              onChange={(value) => set({ bezug: value })}
            />
            <Segments
              label="Einheit der Liquidität"
              options={
                [
                  ["usd", "USD"],
                  ["sol", "SOL"],
                ] as const
              }
              value={unit}
              onChange={(value) => set({ einheit: value })}
            />
          </div>
          <Live {...map} what="Marktkarte">
            {(data) => (
              <>
                <MarketMap
                  data={data}
                  colouring={view.colouring}
                  onOpen={nav.openToken}
                />
                <MapFacts data={data} />
                {unit === "sol" && known && !known.price_reference.current ? (
                  <p className="mi-foot">
                    Es liegt keine belegte USD-Referenz vor. Der Zielbereich ab
                    100.000 $ lässt sich deshalb nicht einzeichnen.
                  </p>
                ) : null}
              </>
            )}
          </Live>
        </section>
        <section className="sr-box" aria-labelledby="mi-top-title">
          <header>
            <div>
              <h2 id="mi-top-title">Beobachtung</h2>
              <small>Höchste Priorität mit aktuell bestandenen Prüfungen</small>
            </div>
            <span className="mi-score">Top 3</span>
          </header>
          <Live {...overview} what="Top 3">
            {(data) => <Top data={data} nav={nav} />}
          </Live>
        </section>
      </div>
      <section className="sr-box" aria-labelledby="mi-screener-title">
        <div className="hb-stock">
          <Segments
            label="Bestand"
            options={
              [
                ["", "Gesamter Marktbestand"],
                ["signale", "Nur Märkte mit Signalkandidaten"],
              ] as const
            }
            value={view.stock}
            onChange={(bestand) => set({ bestand, seite: "" })}
          />
        </div>
        {view.stock === "signale" ? (
          <>
            <header>
              <h2 id="mi-screener-title">Märkte mit Signalkandidaten</h2>
            </header>
            <SignalMarketTable onOpen={nav.openToken} />
          </>
        ) : (
          <>
            <header>
              <h2 id="mi-screener-title">
                Token-Screener{" "}
                <span className="mi-score">
                  {rows.kept?.available ? count(rows.kept.total) : "–"}
                  {Number.isFinite(compared) ? ` / ${count(compared)}` : ""}
                </span>
              </h2>
              <QuickFilters
                query={query}
                watched={watchlist.length}
                unpriced={unpriced}
                nav={nav}
              />
            </header>
            <Filters query={query} unpriced={unpriced} nav={nav} />
            <Live {...rows} what="Token-Screener">
              {(data) => (
                <Rows
                  data={data}
                  query={query}
                  watchlist={watchlist}
                  dollars={dollarsKnown}
                  nav={nav}
                />
              )}
            </Live>
          </>
        )}
      </section>
      {view.token ? (
        <TokenPanel
          key={view.token}
          mint={view.token}
          nav={nav}
          watched={watchlist.includes(view.token)}
        />
      ) : view.view ? (
        <MethodPanel view={view.view} nav={nav} />
      ) : null}
    </div>
  );
}

// --- the four cards ---------------------------------------------------------------------

function Cards({
  data,
  nav,
  quick,
  watched,
}: {
  data: Ready;
  nav: MarketNavigation;
  quick: string;
  watched: number;
}) {
  const s = data.summary ?? {};
  const n = (key: string) =>
    typeof s[key] === "number" ? (s[key] as number) : null;
  const open = (key: string) => {
    const value = n(`open_${key}`);
    return value ? ` · ${count(value)} noch offen` : "";
  };
  const cards: [string, string, LucideIcon, number | null, string, string][] = [
    [
      "all",
      "Token im Vergleich",
      Layers,
      n("compared"),
      `von ${count(n("registered"))} erfassten Token`,
      "blue",
    ],
    [
      "older_liquid",
      "Älter & liquide",
      Clock,
      n("class_OLDER_LIQUID"),
      `≥ 24 Std. und ≥ 100.000 $${open("OLDER_LIQUID")}`,
      "green",
    ],
    [
      "steady",
      "Stetiger Handel",
      ArrowUpRight,
      n("class_STEADY"),
      `Mindestens 10 von 12 Intervallen${open("STEADY")}`,
      "violet",
    ],
    [
      "watch",
      "Merkliste",
      Star,
      watched,
      "Für die Detailprüfung markiert, nur in diesem Browser",
      "orange",
    ],
  ];
  return (
    <div className="mi-cards" role="group" aria-label="Kennzahlen">
      {cards.map(([key, name, Icon, value, hint, tint]) => (
        <button
          key={key}
          type="button"
          aria-pressed={quick === key}
          onClick={() => {
            nav.filter({ quick: key === "all" ? "" : key });
            document
              .getElementById("mi-screener-title")
              ?.scrollIntoView?.({ behavior: "smooth", block: "start" });
          }}
        >
          <span>
            <i data-tint={tint} aria-hidden="true">
              <Icon size={15} />
            </i>
            {name}
          </span>
          <b>{count(value)}</b>
          <small>{hint}</small>
        </button>
      ))}
    </div>
  );
}

// --- the state line -----------------------------------------------------------------------

const TONE: Record<string, string> = {
  ACTIVE: "good",
  BUDGET_PAUSE: "warn",
  NO_MARKET: "warn",
  SILENT: "warn",
  RECOVERING: "warn",
};

function Status({ data, nav }: { data: Ready; nav: MarketNavigation }) {
  const { capture, service, sources } = data;
  const s = data.summary ?? {};
  const today = capture.today;
  const gap = today
    ? Math.max(0, today.day_seconds - today.connected_seconds)
    : null;
  const active = sources.filter((x) => x.enabled).length;
  // Without a heartbeat everything below is what was true then; the time since is
  // unexplained, not a planned pause.
  const lost = capture.state === "NO_HEARTBEAT" || capture.state === "UNKNOWN";
  const since =
    lost && capture.heartbeat_at
      ? Math.max(
          0,
          (Date.parse(data.now) - Date.parse(capture.heartbeat_at)) / 1000,
        )
      : 0;
  const open = Math.min(since, gap ?? 0);
  const then = lost ? "Stand des letzten Lebenszeichens" : undefined;
  const last = s.last_market as { at?: string; mint?: string } | undefined;
  return (
    <details className="mi-status">
      <summary>
        <span className="mi-pill" data-tone={TONE[capture.state] ?? "bad"}>
          {capture.text}
        </span>
        <span>
          Bewertung{" "}
          {service.last_run_at
            ? ago(service.last_run_at, data.now)
            : "noch nie berechnet"}
          {service.stale ? " (veraltet)" : ""}
        </span>
        <span>
          {lost ? (
            "Belegung der Plätze unbekannt"
          ) : (
            <>
              {capture.watching?.length ?? 0} von {capture.slots ?? "–"} Plätzen
              belegt
            </>
          )}
        </span>
        <span>
          {active
            ? `${active} ${active === 1 ? "Quelle" : "Quellen"} aktiv`
            : "Nur eigene Aufzeichnungen"}
        </span>
        <span>
          Heute {gap === null ? "–" : duration(gap)} ohne Marktbeobachtung
        </span>
        <span>
          Budget heute {count(capture.budget?.used_today)} genutzt,{" "}
          {count(capture.budget?.available)} frei
        </span>
        <span className="mi-link">Systemstatus</span>
      </summary>
      <div className="mi-columns-3">
        <div>
          <h3>Datenerfassung</h3>
          <Metric label="Zustand" value={capture.text} />
          <Metric
            label="Lebenszeichen"
            value={ago(capture.heartbeat_at, data.now)}
          />
          <Metric
            label="Launch-Meldungen"
            hint={then}
            value={word(capture.launch_feed)}
          />
          <Metric
            label="Letzter Launch"
            value={ago(capture.last_launch_at, data.now)}
          />
          <Metric
            label="Letzter beobachteter Trade"
            value={ago(capture.last_trade_at, data.now)}
          />
          <Metric
            label="Letzter Markt"
            value={
              last?.mint ? (
                <button
                  type="button"
                  className="sr-link sr-mono"
                  onClick={() => nav.openToken(last.mint!)}
                >
                  {last.mint.slice(0, 4)}…{last.mint.slice(-4)}
                </button>
              ) : (
                "keiner"
              )
            }
          />
        </div>
        <div>
          <h3>Budget und Lücken</h3>
          <Metric
            label="Wallet-Anreicherung"
            hint={
              capture.enrichment_reason
                ? word(capture.enrichment_reason)
                : undefined
            }
            value={word(capture.enrichment)}
          />
          <Metric
            label="Für Marktbeobachtung reserviert"
            value={today ? `${count(today.credits_reserved)} Credits` : "–"}
          />
          <Metric
            label="Heute verbunden"
            value={today ? duration(today.connected_seconds) : "–"}
          />
          <Metric
            label="Geplante Pausen und Wartezeit"
            value={
              today
                ? duration(
                    Math.max(0, (gap ?? 0) - today.outage_seconds - open),
                  )
                : "–"
            }
          />
          {lost ? (
            <Metric
              label="Ungeklärt"
              hint="seit dem letzten Lebenszeichen"
              value={capture.heartbeat_at ? duration(open) : "unbekannt"}
            />
          ) : null}
          <Metric
            label="Störungen"
            value={today ? duration(today.outage_seconds) : "–"}
          />
          <button
            type="button"
            className="sr-link"
            onClick={() => nav.openView("beobachtung")}
          >
            Beobachtung und Kosten vergleichen →
          </button>
        </div>
        <div>
          <h3>Marktauswertung</h3>
          <Metric label="Dauerbetrieb" value={service.text} />
          <Metric
            label="Letzte Bewertung"
            hint={
              service.last_run_failed
                ? `${count(service.last_run_failed)} Märkte fehlerhaft`
                : undefined
            }
            value={moment(service.last_run_at)}
          />
          <Metric
            label="Nächste fällige Prüfung"
            value={moment(
              typeof s.next_evaluation_at === "string"
                ? s.next_evaluation_at.replace(" ", "T")
                : null,
            )}
          />
          <Metric
            label="Marktverzeichnis"
            value={
              service.directory === "ACTIVE"
                ? "freigegeben"
                : "nicht freigegeben"
            }
          />
          <Metric
            label="USD-Referenz"
            value={
              data.price_reference.current
                ? `Stand ${moment(data.price_reference.at)}`
                : "nicht belegt"
            }
          />
          {service.last_error ? (
            <Metric
              label="Letzter Fehler"
              hint={`Kennung ${service.last_error.split(":").at(-1)}`}
              value={
                service.last_error.startsWith("TRANSIENT")
                  ? "vorübergehende Störung"
                  : "Fehler in der Auswertung"
              }
            />
          ) : null}
          {sources.map((x) => (
            <Metric
              key={x.key}
              label={x.name}
              hint={
                x.last_error
                  ? `letzter Fehler ${moment(x.last_error_at)}`
                  : undefined
              }
              value={
                x.enabled
                  ? `aktiv, ${ago(x.last_success_at, data.now)}`
                  : "nicht aktiv"
              }
            />
          ))}
        </div>
      </div>
    </details>
  );
}

// --- top 3 --------------------------------------------------------------------------------

function Top({ data, nav }: { data: Ready; nav: MarketNavigation }) {
  const { items, tests } = data.top;
  return (
    <>
      {items.length ? (
        <ol className="mi-top">
          {items.map((row) => (
            <li key={row.mint}>
              <button type="button" onClick={() => nav.openToken(row.mint)}>
                <TokenBadge mint={row.mint} symbol={row.symbol} />
                <TokenName row={row} />
                <span>
                  <b>
                    <Liquidity row={row} />
                  </b>
                  <small>
                    {(row.unknown_1h ?? 12) < 12
                      ? `${row.unknown_1h ? "≥ " : ""}${row.active_1h}/12 aktiv`
                      : "gerade nicht beobachtet"}
                  </small>
                </span>
                <Score value={row.score} />
              </button>
            </li>
          ))}
        </ol>
      ) : (
        <p className="mi-note">
          Derzeit erfüllt kein Markt alle Bedingungen. Die Liste wird nicht
          aufgefüllt.
        </p>
      )}
      {items.length < 3 ? (
        <ul className="mi-tests" aria-label="Bedingungen der Top 3">
          {tests.map((test) => (
            <li key={test.key}>
              <span>{test.text}</span>
              <b>{count(test.markets)}</b>
            </li>
          ))}
        </ul>
      ) : null}
      <button
        type="button"
        className="sr-link"
        onClick={() => nav.filter({ quick: "older_liquid" })}
      >
        Ältere, liquide Token ansehen →
      </button>
    </>
  );
}
