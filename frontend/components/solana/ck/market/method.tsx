"use client";
import { useState } from "react";
import {
  count,
  moment,
  share,
  tone,
  word,
  type Cell,
  type Efficiency,
  type Methodology,
  type Missing,
  type Scenario,
  type SegmentView,
  type Variant,
} from "@/lib/market";
import { Metric, Segments } from "../strategy/parts";
import type { MarketNavigation } from "./area";
import { CloseButton, Drawer } from "./detail";
import { Live, None } from "./parts";
import { useKept } from "./use-kept";

// The three wide panels behind the page: how the score is built, what the strategies
// did in each market class, and what observation costs.

export const VIEWS = [
  ["methodik", "Bewertungsmodell"],
  ["segmente", "Strategien je Marktklasse"],
  ["beobachtung", "Beobachtung und Kosten"],
] as const;
export type View = (typeof VIEWS)[number][0];

export function MethodPanel({
  view,
  nav,
}: {
  view: View;
  nav: MarketNavigation;
}) {
  return (
    <Drawer
      wide
      label={VIEWS.find((v) => v[0] === view)![1]}
      onClose={nav.close}
    >
      <header className="mi-drawer-head">
        <h1>{VIEWS.find((v) => v[0] === view)![1]}</h1>
        <span className="mi-end">
          <CloseButton onClose={nav.close} />
        </span>
      </header>
      <Segments
        label="Ansicht"
        options={VIEWS}
        value={view}
        onChange={nav.openView}
      />
      {view === "methodik" ? <Method /> : null}
      {view === "segmente" ? <SegmentTable /> : null}
      {view === "beobachtung" ? <Observation /> : null}
    </Drawer>
  );
}

function Method() {
  const { polled, kept } = useKept<Methodology | Missing>(
    "market-intelligence/methodology",
    null,
  );
  return (
    <Live polled={polled} kept={kept} what="Bewertungsmodell">
      {(data) => {
        const pairs = Object.entries(data.correlation?.values ?? {}).flatMap(
          ([a, row]) =>
            Object.entries(row)
              .filter(([b, r]) => a < b && r !== null)
              .map(([b, r]) => ({ a, b, r: r as number })),
        );
        const name = (key: string) =>
          data.components.find((c) => c.key === key)?.name ?? key;
        return (
          <>
            <section className="sr-box">
              <h2>Punkte, höchstens 100</h2>
              <p className="mi-note">
                Die Punkte ordnen, welche Märkte Beobachtung verdienen. Sie
                messen keine Rendite, sind nicht auf Gewinne angepasst und heben
                keine Sicherheitswarnung auf.
              </p>
              {data.components.map((c) => (
                <details key={c.key} className="mi-more">
                  <summary>
                    {c.name} <b>{c.points}</b>
                  </summary>
                  <dl>
                    <dt>Formel</dt>
                    <dd>{c.formula}</dd>
                    <dt>Eingaben und Datenalter</dt>
                    <dd>{c.inputs}</dd>
                    <dt>Begründung</dt>
                    <dd>{c.rationale}</dd>
                    <dt>Unsicherheit</dt>
                    <dd>{c.uncertainty}</dd>
                  </dl>
                </details>
              ))}
              {data.correlation ? (
                <p className="mi-foot">
                  Doppelzählung geprüft an {count(data.correlation.markets)}{" "}
                  Märkten. Stärkste Zusammenhänge:{" "}
                  {pairs
                    .sort((x, y) => Math.abs(y.r) - Math.abs(x.r))
                    .slice(0, 3)
                    .map(
                      (p) =>
                        `${name(p.a)} und ${name(p.b)} ${p.r.toLocaleString("de-DE", { maximumFractionDigits: 2 })}`,
                    )
                    .join("; ") || "nicht berechenbar"}
                  . Komponenten ohne belegte Werte sind nicht berechenbar.
                </p>
              ) : null}
            </section>
            <section className="sr-box">
              <h2>Marktklassen</h2>
              {data.classes.map((c) => (
                <Metric key={c.key} label={c.name} value={c.rule} />
              ))}
              <p className="mi-foot">
                Fehlende Werte sind nie ein Nein: eine nicht belegte Bedingung
                bleibt offen. Fassung {data.rules}.
              </p>
            </section>
            <section className="sr-box">
              <h2>Auffälligkeiten</h2>
              {data.risks.map((r) => (
                <Metric key={r.key} label={r.name} value={r.counter} />
              ))}
            </section>
            <section className="sr-box">
              <h2>Neue Hypothesen</h2>
              <ul className="mi-list">
                {data.hypotheses.document.hypotheses.map((h) => (
                  <li key={h.id}>
                    <b>{h.id}</b> {h.question}
                  </li>
                ))}
              </ul>
              <p className="mi-foot">
                {data.hypotheses.frozen
                  ? "Eingefroren."
                  : "Vorbereitet, noch nicht eingefroren: es läuft keine Bestätigung."}{" "}
                {data.hypotheses.document.test}
              </p>
            </section>
          </>
        );
      }}
    </Live>
  );
}

// --- strategies by class --------------------------------------------------------------------

const NAMES: Record<string, string> = {
  A2: "A Wallet-Nachahmung",
  B3_60: "B Konsens",
  C: "C Marktmuster",
  M: "Vergleichsbasis",
};
const CLASSES = [
  "FRESH",
  "YOUNG",
  "OLDER_LIQUID",
  "PERSISTENT",
  "ESTABLISHED",
  "REACTIVATED",
  "OLDER_UNPROVEN",
  "AGE_UNKNOWN",
];
const DELAYS = ["5", "15", "30", "60", "120"] as const;
const sol = (value: number | null) =>
  value === null ? (
    <None why="keine bewertete Position" />
  ) : (
    <b data-tone={tone(value)}>
      {(value / 1e9).toLocaleString("de-DE", {
        maximumFractionDigits: 3,
        signDisplay: "exceptZero",
      })}
    </b>
  );

function Cells({ name, cell }: { name: string; cell: Cell }) {
  return (
    <tr data-thin={cell.assessable ? undefined : ""}>
      <th scope="row">{name}</th>
      <td>{count(cell.markets)}</td>
      <td>{count(cell.signals)}</td>
      <td>{count(cell.security_checked)}</td>
      <td>{count(cell.entries)}</td>
      <td>{count(cell.exits)}</td>
      <td>{count(cell.not_executable)}</td>
      <td>{count(cell.missing_prices)}</td>
      <td>{sol(cell.net)}</td>
      <td>{sol(cell.median)}</td>
      <td>{share(cell.hit_rate, 0)}</td>
      <td>
        {cell.profit_factor === null
          ? "–"
          : cell.profit_factor.toLocaleString("de-DE", {
              maximumFractionDigits: 2,
            })}
      </td>
      <td>
        {cell.max_drawdown === null ? "–" : sol(-Math.abs(cell.max_drawdown))}
      </td>
      <td>{cell.hold_mean === null ? "–" : `${count(cell.hold_mean)} s`}</td>
      <td>{count(cell.independent_leads)}</td>
      <td>{share(cell.coverage, 0)}</td>
      <td>
        {cell.interval?.status === "COMPUTED" ? (
          <>
            {sol(cell.interval.low ?? null)} bis{" "}
            {sol(cell.interval.high ?? null)}
          </>
        ) : (
          "–"
        )}
      </td>
      <td>{word(cell.verdict)}</td>
    </tr>
  );
}

function SegmentTable() {
  const { polled, kept } = useKept<SegmentView>(
    "market-intelligence/segments",
    null,
  );
  const [delay, setDelay] = useState<(typeof DELAYS)[number]>("30");
  const [variant, setVariant] = useState("A2");
  return (
    <Live polled={polled} kept={kept} what="Strategien je Marktklasse">
      {(data) => {
        const found = data.delays[delay]?.[variant];
        return (
          <section className="sr-box">
            <div className="mi-bar">
              <Segments
                label="Ansatz"
                options={Object.entries(NAMES)}
                value={variant}
                onChange={setVariant}
              />
              <Segments
                label="Zeitversatz"
                options={DELAYS.map((d) => [d, `${d} s`] as const)}
                value={delay}
                onChange={setDelay}
              />
            </div>
            {found ? (
              <div className="mi-scroll">
                <table className="mi-wide">
                  <caption className="ck-sr">
                    {NAMES[variant]} bei {delay} Sekunden Zeitversatz
                  </caption>
                  <thead>
                    <tr>
                      {[
                        "Marktklasse",
                        "Märkte",
                        "Signale",
                        "Sicherheit belegt",
                        "Einstiege",
                        "Ausstiege",
                        "Nicht ausführbar",
                        "Kurs fehlt",
                        "Netto SOL",
                        "Median SOL",
                        "Treffer",
                        "Profitfaktor",
                        "Rückgang SOL",
                        "Haltezeit",
                        "Unabhängige Wallets",
                        "Abdeckung",
                        "90 % je Position",
                        "Aussage",
                      ].map((text) => (
                        <th key={text} scope="col">
                          {text}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {CLASSES.map((key) =>
                      found.segments[key] ? (
                        <Cells
                          key={key}
                          name={data.names[key] ?? word(key)}
                          cell={found.segments[key]}
                        />
                      ) : null,
                    )}
                    <Cells name="Summe" cell={found.total} />
                    <Cells
                      name="Zufällige Vergleichsstichprobe (in der Summe enthalten)"
                      cell={found.sample}
                    />
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="mi-foot">Für diese Auswahl liegt nichts vor.</p>
            )}
            <p className="mi-note" data-tone="warn">
              Hypothetische Ergebnisse. Auswertbar ist eine Klasse erst ab{" "}
              {data.floor.positions} Positionen in {data.floor.tokens} Token.
              Darunter ist keine Aussage über Gewinn oder Verlust möglich.
            </p>
            <p className="mi-foot">
              Jedes Signal zählt in genau einer Klasse, nach dem Wissen zum
              Signalzeitpunkt. Berechnet {moment(data.at)} Uhr.
            </p>
          </section>
        );
      }}
    </Live>
  );
}

// --- observation and cost ---------------------------------------------------------------------

const ROWS: [string, keyof Variant, number, boolean?][] = [
  ["Beobachtete Marktstunden je Tag", "market_hours", 1],
  ["Reservierte Credits je Tag", "credits", 0],
  ["Credits je Marktstunde", "credits_per_market_hour", 0],
  ["Verbundene Zeit", "connected_share", 0, true],
  ["Verbindungen ohne Daten beendet", "idle_share", 0, true],
  ["Neue Händler je Tag", "new_traders", 0],
  ["Credits je neuem Händler", "credits_per_new_trader", 1],
  ["Märkte je Tag", "markets", 0],
  ["Vollständige Marktverläufe", "full_courses", 0],
  ["Abgebrochene Beobachtungen", "aborted_watches", 0],
  ["Ungenutzte Credits", "unused_credits", 0],
];

function Observation() {
  const { polled, kept } = useKept<Efficiency>(
    "market-intelligence/efficiency",
    null,
  );
  return (
    <Live polled={polled} kept={kept} what="Beobachtung und Kosten">
      {(data) => (
        <>
          <Recorded data={data.measured} />
          <section className="sr-box">
            <h2>Vier Arten zu beobachten, simuliert</h2>
            {data.variants ? (
              <div className="mi-scroll">
                <table className="mi-wide">
                  <thead>
                    <tr>
                      <th scope="col">Bei gleichem Tagesbudget</th>
                      {Object.entries(data.variants).map(([key, v]) => (
                        <th key={key} scope="col">
                          {key} {v.name}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {ROWS.map(([text, key, digits, percent]) => (
                      <tr key={key}>
                        <th scope="row">{text}</th>
                        {Object.entries(data.variants!).map(([id, v]) => {
                          const range = v[key] as {
                            mean: number;
                            low: number;
                            high: number;
                          } | null;
                          const show = (value: number) =>
                            percent
                              ? share(value, 0)
                              : value.toLocaleString("de-DE", {
                                  maximumFractionDigits: digits,
                                });
                          return (
                            <td key={id}>
                              {range === null ? (
                                <None why="aus den Aufzeichnungen nicht ableitbar" />
                              ) : (
                                <>
                                  <b>{show(range.mean)}</b>
                                  {range.low !== range.high ? (
                                    <small>
                                      {show(range.low)} bis {show(range.high)}
                                    </small>
                                  ) : null}
                                </>
                              )}
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="mi-foot">
                Zu wenige Aufzeichnungen für eine Simulation.
              </p>
            )}
            <p className="mi-foot">
              {data.validation?.note} {data.limits.join(". ")}. An der laufenden
              Datenerfassung wurde nichts umverteilt.
            </p>
          </section>
          {data.scenarios ? <Scenarios items={data.scenarios} /> : null}
        </>
      )}
    </Live>
  );
}

function Recorded({ data }: { data: Record<string, unknown> }) {
  const n = (key: string) =>
    typeof data[key] === "number" ? (data[key] as number) : null;
  if (data.status !== "MEASURED")
    return (
      <section className="sr-box">
        <h2>Gemessener Betrieb</h2>
        <p className="mi-foot">
          Das Budget-Register war beim Berechnen nicht verbunden.
        </p>
      </section>
    );
  return (
    <section className="sr-box">
      <h2>Gemessener Betrieb</h2>
      <Metric
        label="Zeitraum"
        value={`${moment(data.from as string)} bis ${moment(data.until as string)}`}
      />
      <Metric
        label="Beobachtete Marktstunden"
        value={n("market_hours")?.toLocaleString("de-DE") ?? "–"}
      />
      <Metric
        label="Reservierte Credits je Marktstunde"
        hint="Abrechnung des Anbieters noch nicht belegt"
        value={count(n("credits_per_market_hour"))}
      />
      <Metric
        label="Verbindungen nach zwei Minuten Stille beendet"
        hint={`${count(n("credits_reserved_idle"))} von ${count(n("credits_reserved"))} reservierten Credits`}
        value={share(n("idle_share"), 0)}
      />
      <Metric
        label="Zeit ohne Verbindung"
        value={`${n("without_connection_hours")?.toLocaleString("de-DE") ?? "–"} Std.`}
      />
    </section>
  );
}

const NEEDS: Record<string, string> = {
  E: "Anbieterabfragen",
  F: "Budget oder Plätze",
  G: "Dauerbetrieb",
};
function Scenarios({ items }: { items: Scenario[] }) {
  const cell = (value: number | null) =>
    value === null ? <None why="nicht belegt" /> : count(value);
  return (
    <section className="sr-box">
      <h2>Kostenszenarien</h2>
      <div className="mi-scroll">
        <table className="mi-wide">
          <thead>
            <tr>
              {[
                "Szenario",
                "Märkte zugleich",
                "Marktstunden je Tag",
                "Neue Wallets je Tag",
                "Abfragen je Tag",
                "Credits je Tag, reserviert",
                "Credits je Monat",
                "Warteschlange",
                "Grenzen",
                "Nötige Freigaben",
              ].map((text) => (
                <th key={text} scope="col">
                  {text}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {items.map((s) => (
              <tr key={s.key}>
                <th scope="row">
                  {s.key} {s.name}
                </th>
                <td>{cell(s.markets)}</td>
                <td>{cell(s.market_hours_per_day)}</td>
                <td>{cell(s.new_wallets_per_day)}</td>
                <td>{count(s.requests_per_day)}</td>
                <td>{count(s.credits_reserved_per_day)}</td>
                <td>{count(s.credits_per_month)}</td>
                <td className="mi-text">{s.queue}</td>
                <td className="mi-text">{s.limits}</td>
                <td>{s.needs.map((n) => NEEDS[n] ?? n).join(", ")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mi-foot">
        Planung, keine Reservierung. Kein Szenario ist freigegeben.
      </p>
    </section>
  );
}
