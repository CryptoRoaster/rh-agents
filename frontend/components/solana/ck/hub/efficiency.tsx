"use client";
import { useState } from "react";
import { num } from "@/lib/cockpit";
import { atLeast, atMost, span, STRATEGY } from "@/lib/signals";
import { share } from "@/lib/strategy";
import {
  dayTime,
  hubPath,
  WATCH_END,
  type Efficiency,
  type EfficiencyRow,
  type Procedure,
  type Quantiles,
} from "@/lib/intelligence";
import { Segments } from "../strategy/parts";
import { StrategyMark, useLive } from "../signals/parts";
import { Evidence, Table } from "./evidence";
import { Method } from "./method";
import { Section } from "./operations";
import { Meter, Shown, Source } from "./parts";

// What the credits bought, how many signals came in time, and what other rules would
// have done. The last part is a simulation and says so; none of those rules runs.

const SPANS = [
  ["1", "1 h"],
  ["6", "6 h"],
  ["24", "24 h"],
  ["168", "7 Tage"],
  ["720", "30 Tage"],
] as const;
type Hours = (typeof SPANS)[number][0];

const one = (value: number | null | undefined) =>
  value === null || value === undefined
    ? "–"
    : value.toLocaleString("de-DE", { maximumFractionDigits: 1 });

/** What is at most so much, never less than is shown. */
const up = (value: number) => Math.ceil(value - 1e-6);

export function EfficiencyBox() {
  const [hours, setHours] = useState<Hours>("24");
  const polled = useLive<Efficiency>(hubPath("efficiency", { hours }), 120_000);
  return (
    <Section
      id="effizienz"
      title="Effizienz der Beobachtung"
      aside={
        <Segments
          label="Zeitfenster der Effizienz"
          options={SPANS}
          value={hours}
          onChange={setHours}
        />
      }
    >
      <Shown
        polled={polled}
        what="Effizienz"
        fits={(x) => String(x.hours) === hours}
      >
        {(data) => (
          <>
            <Source part={data.observation} what="Beobachtung">
              {(part) => <Observation data={part} />}
            </Source>
            <h3>Signale: rechtzeitig oder zu spät</h3>
            <Source part={data.signals} what="Signale">
              {(part) =>
                part.rows.length === 0 ? (
                  <div className="sr-empty">
                    In diesem Zeitraum wurde kein Signal aufgezeichnet.
                  </div>
                ) : (
                  <Signals rows={part.rows} classes={part.classes} />
                )
              }
            </Source>
            <h3>Datenqualität und Nachweise</h3>
            <Source part={data.evidence} what="Bericht">
              {(part) => <Evidence data={part} />}
            </Source>
            <h3>Belastbarkeit der Zahlen</h3>
            <Source part={data.method} what="Prüfung der Methode">
              {(part) => <Method data={part} />}
            </Source>
            <h3>Verfahrensvergleich</h3>
            <Source part={data.simulation} what="Simulation">
              {(part) => <Procedures data={part} />}
            </Source>
          </>
        )}
      </Shown>
    </Section>
  );
}

type Ready<K extends "observation" | "simulation"> = Extract<
  Efficiency[K],
  { available: true }
>;

function Observation({ data }: { data: Ready<"observation"> }) {
  const { coverage } = data;
  const facts: [string, string, string][] = [
    [
      "Marktstunden",
      one(coverage.market_hours),
      `davon ${one(coverage.market_hours_with_trades)} mit Trades`,
    ],
    ["Märkte", num(coverage.markets), "verschiedene, mindestens kurz"],
    [
      "Auswertbare Trades",
      num(data.usable_trades),
      `von ${num(data.trades)} empfangenen`,
    ],
    ["Neue Wallets", num(data.new_wallets), `von ${num(data.wallets)} aktiven`],
    [
      "Längste Pause",
      span(coverage.longest_pause_seconds),
      `${num(coverage.pauses)} Pausen`,
    ],
    [
      "Fünf Minuten am Stück",
      num(coverage.at_least["300"] ?? 0),
      "Märkte ohne Unterbrechung",
    ],
  ];
  return (
    <>
      <p>
        <b>{share(coverage.share)}</b> der Zeit wurde mindestens ein Markt
        beobachtet. <Meter value={coverage.share} />
      </p>
      <p className="sr-muted">
        Anteil an allen Trades: unbekannt. Wie viele Trades die Märkte hatten,
        ist nirgends aufgezeichnet.
        {data.complete
          ? ""
          : ` Beobachtungen sind erst ab ${dayTime(data.from)} Uhr aufgezeichnet.`}
      </p>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Größe</th>
              <th scope="col" className="ck-num">
                Gemessen
              </th>
            </tr>
          </thead>
          <tbody>
            {facts.map(([name, value, note]) => (
              <tr key={name}>
                <td data-label="Größe">
                  <b>{name}</b>
                  <small>{note}</small>
                </td>
                <td data-label="Gemessen" className="ck-num">
                  {value}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <h3>Warum Beobachtungen endeten</h3>
      <p className="sr-muted">
        Jede Beobachtung zählt ganz, auch mit ihrem Teil außerhalb des
        Zeitraums. Die Summen liegen deshalb etwas höher als oben.
      </p>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Grund</th>
              <th scope="col" className="ck-num">
                Beobachtungen
              </th>
              <th scope="col" className="ck-num">
                Marktstunden
              </th>
              <th scope="col" className="ck-num">
                Trades
              </th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(data.ends).map(([key, end]) => (
              <tr key={key}>
                <td data-label="Grund">{WATCH_END[key] ?? key}</td>
                <td data-label="Beobachtungen" className="ck-num">
                  {num(end.watches)}
                </td>
                <td data-label="Marktstunden" className="ck-num">
                  {one(end.hours)}
                </td>
                <td data-label="Trades" className="ck-num">
                  {num(end.trades)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

const longest = (value: number | null) =>
  value === null ? "–" : atMost(value);
const quantiles = (value: Quantiles) =>
  value.n
    ? `P75 ${atMost(value.p75)}, P95 ${atMost(value.p95)}, P99 ${atMost(value.p99)}`
    : "kein Fall";

function Signals({
  rows,
  classes,
}: {
  rows: EfficiencyRow[];
  classes: Record<string, string>;
}) {
  const shown = Object.keys(classes).filter((key) =>
    rows.some((row) => row.by_class[key]),
  );
  return (
    <>
      <p className="sr-muted">
        Empfangen ist ein Signal mit dem letzten Trade, den eine Prüfung nutzte.
        Das muss nicht sein eigener sein.
      </p>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Strategie</th>
              <th scope="col" className="ck-num">
                Live empfangen, seit der Dienst läuft
              </th>
              <th scope="col" className="ck-num">
                Davon vor Ablauf gespeichert
              </th>
              <th scope="col" className="ck-num">
                Eingang bis Speicherung, Median
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.strategy}>
                <td data-label="Strategie">
                  <span className="si-strategy">
                    <StrategyMark id={row.strategy} />{" "}
                    <span>
                      {STRATEGY[row.strategy].name}
                      <small>gültig {span(row.valid_seconds)}</small>
                    </span>
                  </span>
                </td>
                <td
                  data-label="Live empfangen, seit der Dienst läuft"
                  className="ck-num"
                >
                  {num(row.live)}
                  {row.before_operation ? (
                    <small>
                      dazu {num(row.before_operation)} vor seinem Start
                    </small>
                  ) : null}
                </td>
                <td
                  data-label="Davon vor Ablauf gespeichert"
                  className="ck-num"
                >
                  {num(row.in_time)}
                  <small>
                    {row.in_time_open === undefined
                      ? "Unsicherheit nicht angegeben"
                      : row.in_time_open
                        ? `${num(row.in_time_open)} zeitlich unsicher`
                        : "keiner zeitlich unsicher"}
                  </small>
                </td>
                <td
                  data-label="Eingang bis Speicherung, Median"
                  className="ck-num"
                >
                  {row.receipt_to_stored_at_least
                    ? `${atLeast(row.receipt_to_stored_at_least.p50)} bis ${longest(row.receipt_to_stored.p50)}`
                    : `höchstens ${longest(row.receipt_to_stored.p50)}`}
                  <small>
                    spätestens gespeichert: {quantiles(row.receipt_to_stored)}
                    {row.missing_moments
                      ? `; ohne ${num(row.missing_moments)}, deren Ende nicht belegt ist`
                      : ""}
                  </small>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Zeitliche Einordnung</th>
              {rows.map((row) => (
                <th key={row.strategy} scope="col" className="ck-num">
                  {row.strategy}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((key) => (
              <tr key={key}>
                <td data-label="Einordnung">{classes[key]}</td>
                {rows.map((row) => (
                  <td
                    key={row.strategy}
                    data-label={`Strategie ${row.strategy}`}
                    className="ck-num"
                  >
                    {num(row.by_class[key] ?? 0)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="sr-muted">
        Rechtzeitig heißt nicht qualifiziert: Sicherheit, Kosten und Ausstieg
        prüft die Signalauswertung getrennt.
      </p>
    </>
  );
}

// What a row takes for granted, in words: never only a better number.
const assumption = (row: Procedure) =>
  [
    row.approval === "NONE" ? null : "braucht eine höhere Anfragegrenze",
    row.checks === "VERIFIED"
      ? null
      : "ändert, was vor der Entscheidung bekannt wäre: Prüfungen offen",
  ]
    .filter(Boolean)
    .join("; ") || "innerhalb der bestehenden Grenzen";

const MODEL: Record<string, string> = {
  time_share: "Zeitabdeckung",
  connected_share: "Zeit mit Verbindung",
  connections: "Verbindungen je Tag",
  idle_share: "Anteil, der durch Stille endet",
  market_hours: "Marktstunden je Tag",
  watches: "Beobachtungen je Tag",
  usable_trades: "Auswertbare Trades je Tag",
};
const ratio = (value: number | null | undefined) =>
  value === null || value === undefined
    ? "–"
    : value.toLocaleString("de-DE", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });

// The model of today's rule against the same hours as they were: every figure, also those it
// misses by more than the coverage.
function Model({
  validation,
}: {
  validation: Ready<"simulation">["validation"];
}) {
  if (!validation) return null;
  const halves = [validation.tuning, validation.evaluation];
  return (
    <details>
      <summary>Wie gut das Modell den Bestand trifft</summary>
      <p>
        Simuliert geteilt durch gemessen, 1,00 wäre genau getroffen. Die Zeilen
        oben sind um keine dieser Abweichungen berichtigt.
      </p>
      <Table
        head={["Größe", "frühere Hälfte", "spätere Hälfte"]}
        rows={Object.entries(MODEL).map(([key, name]) => ({
          key,
          cells: [name, ...halves.map((half) => ratio(half?.[key]?.ratio))],
        }))}
      />
    </details>
  );
}

function Procedures({ data }: { data: Ready<"simulation"> }) {
  // A report of an older kind says nothing of limits and open checks. Its figures alone
  // would look better than they are, so none of them is shown.
  if (!data.primary || data.rows.some((row) => !row.checkable_possible))
    return (
      <p>
        Verfahrensvergleich nicht verfügbar: Die Schnittstelle liefert noch den
        älteren Bericht ohne Angabe, was darin ungeprüft ist.
      </p>
    );
  return (
    <>
      <p>
        Simuliert, nicht gemessen: ein Tag mit unverändertem Budget, gezogen aus
        der Aufzeichnung vom {dayTime(data.evaluation.from)} bis{" "}
        {dayTime(data.evaluation.until)} Uhr. Außer dem Bestand läuft keine
        dieser Regeln. Zeitlich noch möglich heißt: 30 Sekunden nach der
        Speicherung lief die Gültigkeit noch und der Markt wurde weiter
        beobachtet. Kurs und Sicherheit sind dabei nicht geprüft.
      </p>
      <p>
        <b>Explorativ:</b> Die Regeln wurden an derselben Aufzeichnung gewählt,
        an der sie hier gemessen sind. Hauptmaß bleibt „{data.primary.name}“.{" "}
        {data.primary.state === "COMPARABLE"
          ? "Es ist hier vergleichbar."
          : `Es ist hier nicht vergleichbar: ${num(data.primary.cases_in_the_recording.running)} solche Fälle im Betrieb, ${num(data.primary.cases_in_the_recording.fast)} nachgespielt, nötig sind je ${num(data.primary.needed)}.`}{" "}
        Eine hohe Zeitabdeckung ist kein Vorzug für sich: sie kann aus ruhigen
        Märkten mit weniger Trades stammen.
      </p>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Verfahren</th>
              <th scope="col" className="ck-num">
                Zeitabdeckung
              </th>
              <th scope="col" className="ck-num">
                Marktstunden
              </th>
              <th scope="col" className="ck-num">
                Auswertbare Trades
              </th>
              <th scope="col" className="ck-num">
                Rechtzeitig entschieden
              </th>
              <th scope="col" className="ck-num">
                Vollständig prüfbar
              </th>
              <th scope="col" className="ck-num">
                Anfragen je Tag, höchstens
              </th>
              <th scope="col" className="ck-num">
                Beobachtungen ab fünf Minuten
              </th>
              <th scope="col" className="ck-num">
                Zeitlich noch möglich
              </th>
              <th scope="col" className="ck-num">
                Credits
              </th>
            </tr>
          </thead>
          <tbody>
            {data.rows.map((row) => (
              <tr key={row.key}>
                <td data-label="Verfahren">
                  <b>{row.name}</b>
                  <small>{row.key}</small>
                  <small>{assumption(row)}</small>
                </td>
                <td data-label="Zeitabdeckung" className="ck-num">
                  {share(row.time_share.mean)}
                  <small>
                    {share(row.time_share.low)} bis {share(row.time_share.high)}
                  </small>
                </td>
                <td data-label="Marktstunden" className="ck-num">
                  {one(row.market_hours.mean)}
                  <small>
                    {one(row.market_hours_with_trades.mean)} mit Trades
                  </small>
                </td>
                <td data-label="Auswertbare Trades" className="ck-num">
                  {num(Math.round(row.usable_trades.mean))}
                </td>
                <td data-label="Rechtzeitig entschieden" className="ck-num">
                  {num(Math.round(row.decided.mean))}
                  {row.decided_possible.mean > row.decided.mean ? (
                    <small>
                      {`höchstens ${num(up(row.decided_possible.mean))}`}
                    </small>
                  ) : null}
                  <small>
                    {row.credits_per_decided === null
                      ? "Credits je Fall nicht bestimmbar"
                      : `${one(row.credits_per_decided)} Credits je Fall`}
                  </small>
                </td>
                <td data-label="Vollständig prüfbar" className="ck-num">
                  {one(row.checkable.mean)}
                  <small>
                    {row.checks === "VERIFIED"
                      ? "mit dem Wissen des Verfahrens"
                      : `höchstens ${one(up(row.checkable_possible.mean * 10) / 10)}, nicht geprüft`}
                  </small>
                </td>
                <td data-label="Anfragen je Tag, höchstens" className="ck-num">
                  {num(row.most_requests)}
                  <small>
                    {row.approval === "NONE"
                      ? `freigegeben sind ${num(row.requests_allowed)}`
                      : `Freigabe nötig, erlaubt sind ${num(row.requests_allowed)}`}
                  </small>
                </td>
                <td
                  data-label="Beobachtungen ab fünf Minuten"
                  className="ck-num"
                >
                  {one(row.at_least_300.mean)}
                </td>
                <td data-label="Zeitlich noch möglich" className="ck-num">
                  {num(Math.round(row.timely_possible.mean))}
                  <small>
                    {row.timely_possible_per_1000 === null
                      ? "je 1.000 Credits nicht bestimmbar"
                      : `${one(row.timely_possible_per_1000)} je 1.000 Credits`}
                  </small>
                </td>
                <td data-label="Credits" className="ck-num">
                  {num(row.credits.mean)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="sr-muted">
        Die Simulation überschätzt die Zeitabdeckung des Bestands um den Faktor{" "}
        {data.optimism.toLocaleString("de-DE", { maximumFractionDigits: 2 })}.
        Danach gekürzte Zielstufen der Zeitabdeckung an einem schwachen
        simulierten Tag (höchstens einer von zwanzig ist schwächer; Ziele, keine
        Messwerte):{" "}
        {data.targets
          .map(
            (goal) =>
              `${Math.round(goal.share * 100)} %: ${
                goal.state === "SIMULATED_REACHED"
                  ? `simuliert erreicht (${goal.by.join(", ")})`
                  : "nicht erreicht"
              }${
                goal.by_the_mean_only?.length
                  ? `, nur im Mittel: ${goal.by_the_mean_only.join(", ")}`
                  : ""
              }`,
          )
          .join(" · ")}
        .
      </p>
      <Model validation={data.validation} />
      <details>
        <summary>Grenzen der Simulation</summary>
        <ul>
          {data.limits.map((limit) => (
            <li key={limit}>{limit}</li>
          ))}
        </ul>
      </details>
    </>
  );
}
