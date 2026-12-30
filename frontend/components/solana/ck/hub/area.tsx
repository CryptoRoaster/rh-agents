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
  since,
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
import {
  Kept,
  Select,
  StateBadge,
  StrategyMark,
  useLive,
  type Nav,
} from "../signals/parts";
import { useNav } from "../signals/area";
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
    <div className="sr si hb hb-hub">
      <Shown polled={polled} what="Leitstelle">
        {(data) => (
          <>
            <Head data={data} />
            <Alerts alerts={data.alerts} />
            <Cards data={data} />
            <div className="hb-row" data-cols="wide">
              <InflowBox />
              <Priorities nav={nav} now={Date.parse(data.now)} hub={data} />
            </div>
            <Pipeline part={data.signals} />
            <Books part={data.strategies} />
            <div className="hb-row" data-cols="three">
              <Activities />
              <AgentLog />
              <OperationsBrief />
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
          Stand {dayTime(data.now)} Uhr · letzter Trade{" "}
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

// One figure: a short name on the card, the whole one with its basis for the
// pointer and for the screen reader.
type Figure = [
  short: string,
  value: ReactNode,
  href: string,
  basis: string,
  full: string,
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
        <Icon size={16} aria-hidden="true" />
        <h2>{title}</h2>
        <ArrowRight size={14} aria-hidden="true" />
      </Link>
      {away ? (
        <p className="sr-muted" role="status">
          {awayText(away)}
        </p>
      ) : (
        <ul>
          {figures.map(([short, value, target, about, full]) => (
            <li key={short}>
              <Link href={target} title={full}>
                <b>{value}</b>
                <span aria-hidden="true">{short}</span>
                <small aria-hidden="true">{about}</small>
                <span className="ck-sr">{full}</span>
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
  const ready = books.filter((book) => book.confirmed).length;
  const frozen = books.filter((book) => book.frozen_at).length;
  const stock = s ? `Signalbestand seit ${dayTime(s.from)}` : "";
  return (
    <div className="hb-cards" role="group" aria-label="Kennzahlen der Module">
      <Card
        title="Market Intelligence"
        href={HREF.markets}
        icon={ChartScatter}
        away={s || m ? null : missing(markets)}
        basis="Signalmärkte: ganzer Bestand · Abdeckung: 24 h"
        figures={[
          [
            "Signalmärkte",
            s ? num(s.markets) : "–",
            `${HREF.markets}?bestand=signale`,
            m ? `von ${num(m.registered)}` : "",
            `Märkte mit mindestens einem Signalkandidaten${m ? `, von ${num(m.registered)} erfassten` : ""}`,
          ],
          [
            "Dauerhaft aktiv",
            m ? num(m.persistent) : "–",
            `${HREF.markets}?quick=persistent`,
            m?.persistent_open ? `${num(m.persistent_open)} offen` : "",
            `Dauerhaft aktive Märkte${m?.persistent_open ? `, ${num(m.persistent_open)} noch nicht entscheidbar` : ""}`,
          ],
          [
            "Abdeckung",
            m ? share(m.observed_share_24h, 0) : "–",
            `${HREF.operations}#qualitaet`,
            "letzte 24 h",
            "Datenabdeckung: Anteil der letzten 24 h, in dem Handel beobachtet wurde",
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
            "Beteiligt",
            s ? num(s.wallets) : "–",
            HREF.wallets,
            w ? `von ${num(w.traders)}` : "",
            `An Signalen beteiligte Wallets${w ? `, von ${num(w.traders)} beobachteten` : ""}`,
          ],
          [
            "Übergreifend",
            s ? num(s.wallets_across) : "–",
            HREF.wallets,
            "ab 2 Märkten",
            "Marktübergreifend aktive Wallets: Signale in mindestens 2 Märkten",
          ],
          [
            "Gruppen",
            s ? num(s.groups) : "–",
            `${HREF.wallets}?gruppe=1`,
            s && s.conspicuous_group > 1
              ? `größte: ${num(s.conspicuous_group)}`
              : "unabhängig",
            `Unabhängige Gruppen, soweit nachgewiesen${s && s.conspicuous_group > 1 ? `; größte vermutete Gruppe: ${num(s.conspicuous_group)} Wallets` : ""}`,
          ],
        ]}
      />
      <Card
        title="Strategy Research"
        href={HREF.strategies}
        icon={FlaskConical}
        away={missing(strategies)}
        basis="Hypothetische Simulationen, nie addiert"
        figures={[
          [
            "Strategien",
            books.length
              ? `${books[0].key}–${books[books.length - 1].key}`
              : "–",
            `${HREF.strategies}#strategien`,
            `${frozen} eingefroren`,
            `Strategien, ${frozen} mit eingefrorener Regel`,
          ],
          [
            "Simuliert",
            s ? num(s.simulated) : "–",
            signalsHref({ ansicht: "performance" }),
            s ? `${num(s.unresolved)} ungeklärt` : "",
            `Abgeschlossene Simulationen${s ? `, ${num(s.unresolved)} weitere ohne belegten Ausstieg` : ""}`,
          ],
          [
            "Bestanden",
            `${ready} / ${books.length}`,
            `${HREF.strategies}#strategien`,
            "vorwärts geprüft",
            "Vorwärtsprüfung bestanden: gespeichertes Urteil, alle Kriterien",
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
                  "Qualifiziert",
                  num(s.qualified),
                  signalsHref({ ansicht: "pipeline" }),
                  `von ${num(s.signals)}`,
                  `Qualifizierte Paper-Signale, von ${num(s.signals)} Kandidaten`,
                ],
                [
                  "Paper",
                  `${num(s.paper.open)} / ${num(s.paper.closed)}`,
                  signalsHref({ column: "OPEN" }),
                  "offen / beendet",
                  "Paper-Positionen offen / beendet",
                ],
                [
                  "Verworfen",
                  `${num(s.rejected)} / ${num(s.expired)}`,
                  signalsHref({ ansicht: "rejected" }),
                  "abgelehnt / abgel.",
                  "Abgelehnt / abgelaufen, getrennt gezählt",
                ],
              ]
            : []
        }
      />
    </div>
  );
}

const SHOWN = 6;

// The signals in the order of their observation priority. The radar over the same
// signals is on the page of the signals.
function Priorities({ nav, now, hub }: { nav: Nav; now: number; hub: Hub }) {
  const filters = {
    span: nav.filters.span ?? "",
    strategy: nav.filters.strategy ?? "",
  };
  // The minute of the page's clock: the same list is not read again each time.
  const polled = useLive<Answer<Radar>>(
    signalPath("radar", signalQuery(filters, [], now)),
  );
  const best = hub.signals.available ? hub.signals.best_refused : null;
  return (
    <Box
      title="Priorisierte Signale"
      aside={
        <Link
          className="hb-more"
          href={signalsHref(
            Object.fromEntries(
              Object.entries(filters).filter(([, value]) => value),
            ),
          )}
        >
          Radar & Archiv <ArrowRight size={14} aria-hidden="true" />
        </Link>
      }
    >
      <div className="si-filterbar hb-filter">
        <Select
          label="Zeitraum"
          all="Gesamt"
          value={filters.span}
          options={SPANS}
          onChange={(value) => nav.set({ span: value })}
        />
        <Select
          label="Strategie"
          all="Alle"
          value={filters.strategy}
          options={Object.fromEntries(
            STRATEGIES.map((id) => [id, `${id} ${STRATEGY[id].name}`]),
          )}
          onChange={(value) => nav.set({ strategy: value })}
        />
      </div>
      <Kept<Radar>
        polled={polled}
        what="Priorisierte Signale"
        of={`${filters.span}:${filters.strategy}`}
      >
        {(data) =>
          data.items.length === 0 ? (
            <div className="sr-empty">Kein Signal passt zu dieser Auswahl.</div>
          ) : (
            <>
              <ol className="hb-prio">
                {data.items.slice(0, SHOWN).map((item) => (
                  <Priority key={item.key} item={item} nav={nav} now={now} />
                ))}
              </ol>
              <p className="sr-muted">
                {num(Math.min(SHOWN, data.items.length))} von {num(data.total)}{" "}
                nach Beobachtungspriorität. Keine Handelsempfehlung.
              </p>
            </>
          )
        }
      </Kept>
      {best ? <BestRefused item={best} nav={nav} /> : null}
    </Box>
  );
}

function Priority({ item, nav, now }: { item: Item; nav: Nav; now: number }) {
  return (
    <li>
      <button
        type="button"
        onClick={() => nav.set({ signal: item.key }, true)}
        title={`${item.mint} · Strategie ${STRATEGY[item.strategy].name}`}
      >
        <StrategyMark id={item.strategy} />
        <b>{tokenName(item)}</b>
        <StateBadge column={item.column} text={item.state_name} />
        <span className="hb-score">
          {decimal(item.score)}
          <small>/ {item.possible ?? "–"}</small>
        </span>
        <small>
          <span>{item.reason_text}</span>
          <time dateTime={item.signal_at}>
            vor {since(item.signal_at, now)}
          </time>
        </small>
      </button>
    </li>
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
