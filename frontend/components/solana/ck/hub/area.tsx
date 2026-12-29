"use client";
import { useMemo, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import {
  ArrowRight,
  ChartScatter,
  FlaskConical,
  Info,
  Lock,
  Radar as RadarIcon,
  TriangleAlert,
  Wallet,
} from "lucide-react";
import { num } from "@/lib/cockpit";
import { share } from "@/lib/strategy";
import {
  decimal,
  signalPath,
  signalQuery,
  signalsHref,
  SPANS,
  STRATEGIES,
  STRATEGY,
  tokenName,
  type Answer,
  type Item,
  type Radar,
} from "@/lib/signals";
import {
  awayText,
  dayTime,
  HREF,
  hubPath,
  LIFECYCLE,
  stepHref,
  viewHref,
  type Alert,
  type Hub,
  type HubSignals,
  type Part,
} from "@/lib/intelligence";
import { Box } from "../strategy/parts";
import { Kept, Select, useLive, type Nav } from "../signals/parts";
import { useNav } from "../signals/area";
import { RadarView } from "../signals/radar";
import { SignalPanel } from "../signals/detail";
import { Activities, AgentLog } from "./feed";
import { InflowBox } from "./inflow";
import { OperationsBrief } from "./brief";
import { Shown, State, toneOf, type Tone } from "./parts";
import { Books } from "./books";

// The control centre: one page over all modules. It reads what they stored, starts
// nothing and releases nothing. Every figure leads to the records behind it.

export function IntelligenceHub() {
  const nav = useHubNav();
  const polled = useLive<Hub>(hubPath(""), 30_000);
  return (
    <div className="sr si hb">
      <Shown polled={polled} what="Leitstelle">
        {(data) => (
          <>
            <Head data={data} />
            <Alerts alerts={data.alerts} />
            <Cards data={data} />
            <div className="hb-row" data-cols="wide">
              <InflowBox />
              <OperationsBrief />
            </div>
            <HubRadar nav={nav} now={Date.parse(data.now)} hub={data} />
            <Pipeline part={data.signals} />
            <Books part={data.strategies} />
            <div className="hb-row">
              <Activities />
              <AgentLog />
            </div>
          </>
        )}
      </Shown>
      {nav.open ? (
        <SignalPanel key={nav.open} signal={nav.open} nav={nav} />
      ) : null}
    </div>
  );
}

// The signal panel opens here as it does on its own page. What it filters is the
// archive, so those of its buttons lead there.
function useHubNav(): Nav {
  const nav = useNav();
  const router = useRouter();
  return useMemo(
    () => ({
      ...nav,
      set: (values, push) =>
        "ansicht" in values
          ? router.push(
              signalsHref(
                Object.fromEntries(
                  Object.entries(values).filter(([, value]) => value),
                ),
              ),
            )
          : nav.set(values, push),
    }),
    [nav, router],
  );
}

function Head({ data }: { data: Hub }) {
  const { markets, signals } = data;
  const states: [string, Tone, string][] = [
    markets.available
      ? ["Erfassung", toneOf(markets.capture.state), markets.capture.text]
      : ["Erfassung", "bad", awayText(markets.reason)],
    signals.available
      ? ["Signale", toneOf(signals.service.state), signals.service.name]
      : ["Signale", "bad", awayText(signals.reason)],
  ];
  return (
    <header className="sr-head">
      <div>
        <h1>Intelligence Hub</h1>
        <p>
          Stand {dayTime(data.now)} Uhr (Berlin) · letzter Trade{" "}
          {markets.available ? dayTime(markets.capture.last_trade_at) : "–"} ·
          letztes Signal {signals.available ? dayTime(signals.until) : "–"}
        </p>
      </div>
      <div className="hb-modes">
        {states.map(([name, tone, text]) => (
          <Link key={name} href={HREF.operations} title={`${name}: ${text}`}>
            <State tone={tone}>
              {name}: {text}
            </State>
          </Link>
        ))}
        <span className="hb-lock">
          <Lock size={13} aria-hidden="true" /> Passiv · Handel gesperrt
        </span>
      </div>
    </header>
  );
}

function Alerts({ alerts }: { alerts: Alert[] }) {
  if (alerts.length === 0)
    return <p className="sr-muted">Keine offenen Hinweise.</p>;
  return (
    <ul className="hb-alerts" aria-label="Hinweise">
      {alerts.map((alert) => (
        <li key={`${alert.code}:${alert.text}`} data-level={alert.level}>
          <Link href={viewHref(alert.view)}>
            {alert.level === "info" ? (
              <Info size={14} aria-hidden="true" />
            ) : (
              <TriangleAlert size={14} aria-hidden="true" />
            )}
            {alert.text}
            <ArrowRight size={13} aria-hidden="true" />
          </Link>
        </li>
      ))}
    </ul>
  );
}

type Figure = [
  label: string,
  value: ReactNode,
  href: string,
  hint?: string | null,
];

function Card({
  title,
  href,
  icon: Icon,
  basis,
  away,
  figures,
}: {
  title: string;
  href: string;
  icon: typeof Wallet;
  basis: string;
  away?: string | null;
  figures: Figure[];
}) {
  return (
    <section className="sr-box hb-card" aria-label={title}>
      <Link href={href} className="hb-card-title">
        <Icon size={17} aria-hidden="true" />
        <h2>{title}</h2>
        <ArrowRight size={15} aria-hidden="true" />
      </Link>
      {away ? (
        <p className="sr-muted" role="status">
          {awayText(away)}
        </p>
      ) : (
        <ul>
          {figures.map(([label, value, target, hint]) => (
            <li key={label}>
              <Link href={target}>
                <b>{value}</b>
                <span>
                  {label}
                  {hint ? <small>{hint}</small> : null}
                </span>
              </Link>
            </li>
          ))}
        </ul>
      )}
      <small>{basis}</small>
    </section>
  );
}

const missing = (...parts: Part<unknown>[]): string | null => {
  const found = parts.find((part) => !part.available);
  return found && !found.available ? found.reason : null;
};

function Cards({ data }: { data: Hub }) {
  const { markets, signals, wallets, strategies } = data;
  const s = signals.available ? signals : null;
  const m = markets.available ? markets : null;
  const w = wallets.available ? wallets : null;
  const books = strategies.available ? strategies.items : [];
  const ready = books.filter((book) =>
    book.progress.forward.every((item) => item.met),
  ).length;
  const stock = s ? `Signalbestand seit ${dayTime(s.from)}` : "";
  return (
    <div className="hb-cards" role="group" aria-label="Kennzahlen der Module">
      <Card
        title="Market Intelligence"
        href={HREF.markets}
        icon={ChartScatter}
        away={s || m ? null : missing(markets)}
        basis="Signalmärkte: gesamter Signalbestand. Abdeckung: letzte 24 h."
        figures={[
          [
            "Signalmärkte",
            s ? num(s.markets) : "–",
            `${HREF.markets}?bestand=signale`,
            m ? `von ${num(m.registered)} erfassten Märkten` : null,
          ],
          [
            "Dauerhaft aktive Märkte",
            m ? num(m.persistent) : "–",
            `${HREF.markets}?quick=persistent`,
            m?.persistent_open
              ? `${num(m.persistent_open)} noch nicht entscheidbar`
              : null,
          ],
          [
            "Datenabdeckung",
            m ? share(m.observed_share_24h, 0) : "–",
            `${HREF.operations}#qualitaet`,
            "der letzten 24 h beobachtet",
          ],
        ]}
      />
      <Card
        title="Wallet Intelligence"
        href={HREF.wallets}
        icon={Wallet}
        away={s || w ? null : missing(wallets)}
        basis={stock}
        figures={[
          [
            "Beteiligte Wallets",
            s ? num(s.wallets) : "–",
            HREF.wallets,
            w ? `von ${num(w.traders)} beobachteten` : null,
          ],
          [
            "Marktübergreifend aktiv",
            s ? num(s.wallets_across) : "–",
            HREF.wallets,
            "Signale in mindestens 2 Märkten",
          ],
          [
            "Unabhängige Gruppen",
            s ? num(s.groups) : "–",
            `${HREF.wallets}?gruppe=1`,
            s && s.conspicuous_group > 1
              ? `größte vermutete Gruppe: ${num(s.conspicuous_group)} Wallets`
              : "soweit nachgewiesen",
          ],
        ]}
      />
      <Card
        title="Strategy Research"
        href={HREF.strategies}
        icon={FlaskConical}
        away={missing(strategies)}
        basis="Simulationen sind hypothetisch; Strategien werden nicht addiert."
        figures={[
          [
            "Strategien",
            books.length
              ? `${books[0].key}–${books[books.length - 1].key}`
              : "–",
            `${HREF.strategies}#strategien`,
            `${books.filter((book) => book.frozen_at).length} mit eingefrorener Regel`,
          ],
          [
            "Abgeschlossene Simulationen",
            s ? num(s.simulated) : "–",
            signalsHref({ ansicht: "performance" }),
            s ? `${num(s.unresolved)} ohne belegten Ausstieg` : null,
          ],
          [
            "Vorwärtsprüfung bestanden",
            `${ready} / ${books.length}`,
            `${HREF.strategies}#strategien`,
            "alle Mindestkriterien erfüllt",
          ],
        ]}
      />
      <Card
        title="Signal Intelligence"
        href={HREF.signals}
        icon={RadarIcon}
        away={missing(signals)}
        basis={stock}
        figures={
          s
            ? [
                [
                  "Qualifizierte Paper-Signale",
                  num(s.qualified),
                  signalsHref({ column: "SIGNAL" }),
                  `von ${num(s.signals)} Kandidaten`,
                ],
                [
                  "Paper offen / beendet",
                  `${num(s.paper.open)} / ${num(s.paper.closed)}`,
                  signalsHref({ column: "OPEN" }),
                  null,
                ],
                [
                  "Abgelehnt / abgelaufen",
                  `${num(s.rejected)} / ${num(s.expired)}`,
                  signalsHref({ ansicht: "rejected" }),
                  "getrennt gezählt",
                ],
              ]
            : []
        }
      />
    </div>
  );
}

function HubRadar({ nav, now, hub }: { nav: Nav; now: number; hub: Hub }) {
  const filters = {
    span: nav.filters.span ?? "",
    strategy: nav.filters.strategy ?? "",
  };
  // The minute of the page's clock: the same radar is not read again each time.
  const polled = useLive<Answer<Radar>>(
    signalPath("radar", signalQuery(filters, [], now)),
  );
  const best = hub.signals.available ? hub.signals.best_refused : null;
  return (
    <section className="hb-radar" aria-label="Aktuell relevante Signale">
      <div className="sr-box si-filterbar">
        <Select
          label="Zeitraum"
          all="Gesamt"
          value={filters.span}
          options={SPANS}
          onChange={(value) => nav.set({ span: value, punkt: "" })}
        />
        <Select
          label="Strategie"
          all="Alle"
          value={filters.strategy}
          options={Object.fromEntries(
            STRATEGIES.map((id) => [id, `${id} ${STRATEGY[id].name}`]),
          )}
          onChange={(value) => nav.set({ strategy: value, punkt: "" })}
        />
        {best ? <BestRefused item={best} nav={nav} /> : null}
        <Link
          className="hb-more"
          href={signalsHref(
            Object.fromEntries(
              Object.entries(filters).filter(([, value]) => value),
            ),
          )}
        >
          Signalarchiv <ArrowRight size={14} aria-hidden="true" />
        </Link>
      </div>
      <Kept<Radar>
        polled={polled}
        what="Radar"
        of={`${filters.span}:${filters.strategy}`}
      >
        {(data) => <RadarView data={data} nav={nav} now={now} />}
      </Kept>
    </section>
  );
}

function BestRefused({ item, nav }: { item: Item; nav: Nav }) {
  return (
    <button
      type="button"
      className="sr-link hb-best"
      onClick={() => nav.set({ signal: item.key, reiter: "evidence" }, true)}
    >
      Höchster Score {decimal(item.score)} von {item.possible ?? "–"} (
      {tokenName(item)}, {item.strategy}) trotzdem{" "}
      {item.state_name.toLowerCase()}: {item.reason_text}
    </button>
  );
}

function Pipeline({ part }: { part: Part<HubSignals> }) {
  if (!part.available)
    return (
      <Box title="Signal-Pipeline">
        <p className="sr-muted" role="status">
          {awayText(part.reason)}
        </p>
      </Box>
    );
  const known = new Set(LIFECYCLE.flatMap((step) => step.states));
  // A state the store knows and this page does not is shown, never dropped.
  const unknown = Object.keys(part.states).filter((key) => !known.has(key));
  const steps: (typeof LIFECYCLE)[number][] = [
    ...LIFECYCLE,
    ...unknown.map((key) => ({
      name: part.state_names[key] ?? key,
      states: [key],
      filter: { state: key },
    })),
  ];
  return (
    <Box
      title="Signal-Pipeline"
      aside={
        <span className="sr-muted">
          {num(part.signals)} Kandidaten · jede Phase öffnet das Archiv
        </span>
      }
    >
      <ol className="hb-steps">
        {steps.map((step) => {
          const count = step.states.reduce(
            (sum, key) => sum + (part.states[key] ?? 0),
            0,
          );
          return (
            <li key={step.name} data-empty={count === 0 ? "" : undefined}>
              <Link href={stepHref(step.filter)}>
                <b>{num(count)}</b>
                <span>{step.name}</span>
              </Link>
            </li>
          );
        })}
      </ol>
    </Box>
  );
}
