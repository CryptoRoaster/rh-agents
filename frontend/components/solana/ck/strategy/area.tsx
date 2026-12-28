"use client";
import { useCallback, useMemo, type ReactNode } from "react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { ArrowUpRight, Info, RotateCcw } from "lucide-react";
import { num, when } from "@/lib/cockpit";
import {
  ADVANCED,
  DEFAULTS,
  FILTER_NAME,
  FILTER_TEXT,
  FILTERS,
  filtersOf,
  panelOf,
  researchPath,
  SERIES,
  share,
  signed,
  signedShare,
  tone,
  type FilterKey,
  type Filters,
  type Overview,
  type StrategyView,
} from "@/lib/strategy";
import { useRead } from "../shell";
import { Performance, Spark, type ChartMetric } from "./charts";
import { Matrix, type MatrixView } from "./matrix";
import { ResearchPanel } from "./panel";
import { Box, Kept, Letter, Segments, Stat, Track } from "./parts";

// Strategy Research: three approaches and their baselines on recorded markets.
// One filter bar (its state is the URL) drives every card, chart, table and the
// side panel. The page reads stored results; it starts no computation and no
// provider call. Every figure is hypothetical and none is a trade release.

type Ready = Extract<Overview, { available: true }>;
const NAV = [
  ["sensitivity", "Sensitivität"],
  ["signals:A2", "Signale"],
  ["consensus", "Konsens"],
  ["patterns", "Muster"],
  ["wallets", "Wallets"],
  ["validation", "Validierung"],
] as const;

export interface Navigation {
  filters: Filters;
  extra: (key: string) => string;
  open: (panel: string, extra?: Record<string, string>) => void;
  close: () => void;
  set: (values: Record<string, string>) => void;
  href: string;
}

// Panel state besides the filters: they live in the URL too, so back, forward
// and a shared link restore exactly what was on screen.
const PANEL_KEYS = ["panel", "anzeige", "seite", "token"];

function useNavigation(): Navigation {
  const params = useSearchParams();
  const pathname = usePathname();
  const router = useRouter();
  const text = params.toString();
  const filters = useMemo(() => filtersOf(new URLSearchParams(text)), [text]);
  const go = useCallback(
    (change: (query: URLSearchParams) => void, push: boolean) => {
      const query = new URLSearchParams(text);
      change(query);
      const next = query.toString();
      const href = next ? `${pathname}?${next}` : pathname;
      if (push) router.push(href, { scroll: false });
      else router.replace(href, { scroll: false });
    },
    [text, pathname, router],
  );
  const open = useCallback(
    (panel: string, extra: Record<string, string> = {}) =>
      go((query) => {
        for (const key of PANEL_KEYS) query.delete(key);
        query.set("panel", panel);
        for (const [key, value] of Object.entries(extra)) query.set(key, value);
      }, true),
    [go],
  );
  const close = useCallback(
    () => go((query) => PANEL_KEYS.forEach((key) => query.delete(key)), false),
    [go],
  );
  const set = useCallback(
    (values: Record<string, string>) =>
      go((query) => {
        for (const [key, value] of Object.entries(values))
          if (value === "" || value === DEFAULTS[key as FilterKey])
            query.delete(key);
          else query.set(key, value);
      }, false),
    [go],
  );
  const extra = useCallback(
    (key: string) => new URLSearchParams(text).get(key) ?? "",
    [text],
  );
  return {
    filters,
    extra,
    open,
    close,
    set,
    href: text ? `${pathname}?${text}` : pathname,
  };
}

export function StrategyResearch() {
  const nav = useNavigation();
  const overview = useRead<Overview>(researchPath("", nav.filters));
  const metric = (
    ["net", "drawdown", "return"].includes(nav.extra("kurve"))
      ? nav.extra("kurve")
      : "net"
  ) as ChartMetric;
  const matrix = (
    ["result", "costs", "exclusions", "validation"].includes(
      nav.extra("matrix"),
    )
      ? nav.extra("matrix")
      : "result"
  ) as MatrixView;
  const panel = panelOf(nav.extra("panel"));
  return (
    <div className="sr">
      <header className="sr-head">
        <div>
          <h1>Strategy Research</h1>
          <p>
            Drei Ansätze im Vergleich · Aufgezeichnete Märkte · Keine
            Handelsfreigabe
          </p>
        </div>
        <Segments
          label="Zeitraum"
          value={nav.filters.period}
          options={FILTERS.period.map(
            (key) => [key, FILTER_TEXT.period[key]] as const,
          )}
          onChange={(period) => nav.set({ period })}
        />
      </header>
      <nav className="sr-nav" aria-label="Ansichten der Strategieforschung">
        {NAV.map(([key, text]) => (
          <button key={key} type="button" onClick={() => nav.open(key)}>
            {text}
          </button>
        ))}
        <button type="button" onClick={() => nav.open("methodology")}>
          <Info size={15} aria-hidden="true" /> Methodik
        </button>
        <Link href="/solana/wallets">Wallet Intelligence →</Link>
      </nav>
      <FilterBar nav={nav} />
      <Kept polled={overview} what="Strategievergleich">
        {(data) => (
          <>
            <Notices data={data} filters={nav.filters} />
            <div className="sr-cards" role="group" aria-label="Strategien">
              {data.strategies
                .filter((s) => ["A", "B", "C"].includes(s.id))
                .map((s) => (
                  <Card
                    key={s.id}
                    item={s}
                    reasons={data.reasons}
                    filters={nav.filters}
                    onOpen={() => nav.open(`detail:${s.id}`)}
                  />
                ))}
            </div>
            <div className="sr-pair">
              <Performance
                strategies={data.strategies.filter((s) =>
                  ["A", "B", "C", "M"].includes(s.id),
                )}
                metric={metric}
                onMetric={(value) =>
                  nav.set({ kurve: value === "net" ? "" : value })
                }
                days={data.window.days}
                sample={nav.filters.sample}
              />
              <Coverage data={data} nav={nav} />
            </div>
            <Matrix
              strategies={data.strategies}
              view={matrix}
              onView={(value) =>
                nav.set({ matrix: value === "result" ? "" : value })
              }
              onOpen={(id) => nav.open(`detail:${id}`)}
            />
            <Freshness data={data} />
          </>
        )}
      </Kept>
      {panel ? <ResearchPanel panel={panel} nav={nav} /> : null}
    </div>
  );
}

// --- filters -----------------------------------------------------------------------------

function Choice({ name, nav }: { name: FilterKey; nav: Navigation }) {
  return (
    <label>
      {FILTER_NAME[name]}
      <select
        value={nav.filters[name]}
        onChange={(event) => nav.set({ [name]: event.target.value })}
      >
        {FILTERS[name].map((key) => (
          <option key={key} value={key}>
            {FILTER_TEXT[name][key]}
          </option>
        ))}
      </select>
    </label>
  );
}

function FilterBar({ nav }: { nav: Navigation }) {
  const active = ADVANCED.filter((key) => nav.filters[key] !== DEFAULTS[key]);
  const reset = () =>
    nav.set(Object.fromEntries(Object.keys(DEFAULTS).map((key) => [key, ""])));
  return (
    <div className="sr-box sr-filters" role="group" aria-label="Filter">
      <Choice name="delay" nav={nav} />
      <Choice name="size" nav={nav} />
      <Choice name="cost" nav={nav} />
      <Choice name="security" nav={nav} />
      <Segments
        label="Stichprobe"
        value={nav.filters.sample}
        options={FILTERS.sample.map(
          (key) => [key, FILTER_TEXT.sample[key]] as const,
        )}
        onChange={(sample) => nav.set({ sample })}
      />
      <button
        type="button"
        className="sr-icon"
        aria-label="Filter zurücksetzen"
        title="Filter zurücksetzen"
        onClick={reset}
      >
        <RotateCcw size={17} aria-hidden="true" />
      </button>
      <details open={active.length > 0 ? true : undefined}>
        <summary>
          Weitere Filter{active.length ? ` (${active.length} aktiv)` : ""}
        </summary>
        <div className="sr-more">
          {ADVANCED.map((key) => (
            <Choice key={key} name={key} nav={nav} />
          ))}
        </div>
      </details>
    </div>
  );
}

// --- what limits the figures below -----------------------------------------------------------

function Notices({ data, filters }: { data: Ready; filters: Filters }) {
  const notes: ReactNode[] = [];
  if (filters.security === "theoretical")
    notes.push(
      <>
        <strong>Theoretische Obergrenze.</strong> Märkte ohne
        Sicherheitsnachweis sind mitgezählt. Ein solcher Einstieg wäre nicht
        zulässig.
      </>,
    );
  if (filters.cost === "none")
    notes.push(
      <>
        <strong>Ohne Kosten.</strong> Nur Referenz, so nicht erreichbar.
      </>,
    );
  if (!data.window.complete)
    notes.push(
      <>
        <strong>
          {data.window.days_observed} von {data.window.days_requested} Tagen
          aufgezeichnet.
        </strong>{" "}
        {data.window.observed_from
          ? `Daten gibt es seit ${when(data.window.observed_from)}, mit Lücken.`
          : "Für diesen Zeitraum gibt es keine Daten."}
      </>,
    );
  if (notes.length === 0) return null;
  return (
    <ul className="sr-notices">
      {notes.map((note, index) => (
        <li key={index}>{note}</li>
      ))}
    </ul>
  );
}

// --- the three cards -------------------------------------------------------------------------

export function emptyReason(
  item: StrategyView,
  reasons: Record<string, string>,
  filters: Filters,
): { title: string; text: string } {
  if (filters.profile !== "any" && !["A", "B"].includes(item.id))
    return {
      title: "Filter passt nicht",
      text: "Der Filter Handelsprofil gilt nur für Strategien mit Wallet-Bezug.",
    };
  if (item.signals === 0)
    return {
      title: "Kein Signal",
      text: "In diesem Zeitraum hat die Regel nicht ausgelöst.",
    };
  const top = Object.entries(item.funnel)
    .filter(([key, count]) => key !== "COUNTED" && count > 0)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 2)
    .map(([key, count]) => `${reasons[key] ?? key}: ${num(count)}`);
  return {
    title: "Noch nicht bewertbar",
    text: `${num(item.signals)} Signale, keines vollständig belegt. ${top.join(", ")}.`,
  };
}

function Card({
  item,
  reasons,
  filters,
  onOpen,
}: {
  item: StrategyView;
  reasons: Record<string, string>;
  filters: Filters;
  onOpen: () => void;
}) {
  const f = item.figures;
  const empty = f.positions === 0 ? emptyReason(item, reasons, filters) : null;
  return (
    <button
      type="button"
      className="sr-card"
      style={{ "--c": SERIES[item.id].color } as React.CSSProperties}
      onClick={onOpen}
      aria-label={`${SERIES[item.id].name}: Details öffnen`}
    >
      <span className="sr-card-head">
        <Letter id={item.id} />
        <strong>{SERIES[item.id].name}</strong>
        <span className="sr-badge">
          {item.research_status === "VALIDATED" ? "Bestätigt" : "Explorativ"}
        </span>
        <ArrowUpRight size={18} aria-hidden="true" />
      </span>
      {empty ? (
        <span className="sr-card-empty">
          <b>{empty.title}</b>
          <small>{empty.text}</small>
        </span>
      ) : (
        <span className="sr-card-value">
          <span>
            <small>
              {filters.cost === "none" ? "Brutto-PnL" : "Netto-PnL"}
            </small>
            <span className="sr-big" data-tone={tone(f.net)}>
              {signed(f.net)} <em>SOL</em>
            </span>
          </span>
          <Spark points={item.curve} id={item.id} />
        </span>
      )}
      <span className="sr-stats">
        <Stat
          label="Positionen"
          value={`${num(f.positions)} von ${num(item.signals)}`}
        />
        <Stat label="Treffer" value={share(f.hit_rate)} />
        <Stat label="ROI" value={signedShare(f.roi)} />
      </span>
    </button>
  );
}

// --- coverage --------------------------------------------------------------------------------

function Coverage({ data, nav }: { data: Ready; nav: Navigation }) {
  const items = data.strategies.filter((s) => ["A", "B", "C"].includes(s.id));
  const warned = items.filter((s) => s.sample_warning);
  return (
    <Box
      title="Datenabdeckung"
      aside={
        <button
          type="button"
          className="sr-icon"
          aria-label="Datenabdeckung erklären"
          onClick={() => nav.open("methodology")}
        >
          <Info size={17} aria-hidden="true" />
        </button>
      }
    >
      <p className="sr-muted">Bewertete Positionen von erkannten Signalen</p>
      {items.map((s) => {
        const entry =
          (s.funnel.ENTRY_UNKNOWN ?? 0) + (s.funnel.LATE_INFORMATION ?? 0);
        const exit = s.funnel.EXIT_UNKNOWN ?? 0;
        return (
          <div className="sr-cover" key={s.id}>
            <div className="sr-metric">
              <span>{SERIES[s.id].short}</span>
              <b>
                {num(s.figures.positions)} / {num(s.signals)} ·{" "}
                {share(s.coverage)}
              </b>
            </div>
            <Track
              part={s.figures.positions}
              whole={s.signals}
              color={SERIES[s.id].color}
            />
            <small>
              Sicherheit belegt {num(s.security_passed)} · Einstieg fehlt{" "}
              {num(entry)} · Ausstieg fehlt {num(exit)} · ausgeschlossen{" "}
              {num(s.signals - s.figures.positions - entry - exit)}
            </small>
          </div>
        );
      })}
      <div className="sr-note">
        <b>
          {num(data.common_cases)}{" "}
          {data.common_cases === 1 ? "gemeinsamer Fall" : "gemeinsame Fälle"}
        </b>
        <br />
        {nav.filters.sample === "common"
          ? "Alle drei Ansätze und die Basis werden an denselben Fällen verglichen."
          : "Die Fallzahlen unterscheiden sich. Für einen direkten Vergleich auf „Gemeinsame“ wechseln."}
        {warned.length ? (
          <>
            <br />
            {warned.map((s) => SERIES[s.id].short).join(", ")}: Viele Ausstiege
            sind nicht belegt. Das Ergebnis kann besser wirken, als es ist.
          </>
        ) : null}
      </div>
      <button
        type="button"
        className="sr-more-link"
        onClick={() => nav.open("sensitivity")}
      >
        Zeitversatz untersuchen →
      </button>
    </Box>
  );
}

function Freshness({ data }: { data: Ready }) {
  const o = data.operation;
  return (
    <footer className="sr-fresh">
      Letzter Trade {when(o.newest_trade_at)} · letzte Prüfung{" "}
      {when(o.last_check?.started_at)} · letzte Berechnung{" "}
      {when(o.last_work?.started_at)} · {num(o.markets)} Märkte,{" "}
      {num(o.markets_pending)} ausstehend, {num(o.markets_failed)} Fehler ·
      Regeln {data.protocol.protocol}, eingefroren{" "}
      {when(data.protocol.frozen_at)}
      {o.stale ? (
        <strong> · Stand veraltet: seit über 3 Stunden keine Prüfung</strong>
      ) : null}
    </footer>
  );
}
