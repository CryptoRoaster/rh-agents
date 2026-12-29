"use client";
import { useState, type ReactNode } from "react";
import { ratio, share, signed, sol } from "@/lib/strategy";
import {
  CLASSES,
  decimal,
  signalPath,
  span,
  stamp,
  STRATEGIES,
  STRATEGY,
  type Answer,
  type GridRow,
  type Performance,
  type Preference,
  type Research,
  type SampleId,
  type StrategyId,
  type Summary,
} from "@/lib/signals";
import { short } from "@/lib/cockpit";
import Link from "next/link";
import { Box, Segments } from "../strategy/parts";
import { Curves, Distribution } from "./charts";
import {
  Amount,
  Kept,
  StrategyMark,
  StrategyText,
  useLive,
  type Nav,
} from "./parts";

const PERIODS = [
  ["24h", "24 Stunden"],
  ["7d", "7 Tage"],
  ["30d", "30 Tage"],
  ["90d", "90 Tage"],
  ["all", "Gesamt"],
  ["custom", "Zeitraum"],
] as const;
type Period = (typeof PERIODS)[number][0];

// A day of the picker is a day in Berlin, whatever this computer's zone is.
export function berlinDay(day: string, end = false): string | null {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return null;
  const midnight = (value: number) => {
    const offset = (at: number) => {
      const parts = new Intl.DateTimeFormat("en-US", {
        timeZone: "Europe/Berlin",
        timeZoneName: "longOffset",
      }).formatToParts(at);
      const text = parts.find((x) => x.type === "timeZoneName")?.value ?? "";
      const found = /([+-])(\d{2}):(\d{2})/.exec(text);
      return found
        ? (found[1] === "-" ? -1 : 1) *
            (Number(found[2]) * 60 + Number(found[3]))
        : 0;
    };
    const first = value - offset(value) * 60_000;
    return value - offset(first) * 60_000;
  };
  const start = Date.parse(`${day}T00:00:00Z`);
  if (Number.isNaN(start)) return null;
  return new Date(midnight(end ? start + 86_400_000 : start))
    .toISOString()
    .replace(".000", "");
}

export function PerformanceView({ nav }: { nav: Nav }) {
  const asked = nav.get("zeitraum") as Period;
  const period = PERIODS.some(([key]) => key === asked) ? asked : "all";
  const from = nav.get("von");
  const to = nav.get("bis");
  const sample: SampleId =
    nav.get("reihe") === "research" ? "research" : "secure";
  const start = berlinDay(from);
  const end = berlinDay(to, true);
  const valid =
    period !== "custom" || (start !== null && end !== null && start < end);
  const query = new URLSearchParams({ period });
  if (period === "custom" && start && end) {
    query.set("since", start);
    query.set("until", end);
  }
  const polled = useLive<Answer<Performance>>(
    valid ? signalPath("performance", query.toString()) : null,
    // A stored period is one row; an own period is computed for each request.
    period === "custom" ? null : 60_000,
  );
  return (
    <>
      <div className="sr-box si-filterbar">
        <Segments
          label="Zeitraum"
          options={PERIODS}
          value={period}
          onChange={(value) =>
            nav.set({ zeitraum: value === "all" ? "" : value })
          }
        />
        {period === "custom" ? (
          <>
            <label>
              <span>Von</span>
              <input
                type="date"
                value={from}
                onChange={(e) => nav.set({ von: e.target.value })}
              />
            </label>
            <label>
              <span>Bis</span>
              <input
                type="date"
                value={to}
                onChange={(e) => nav.set({ bis: e.target.value })}
              />
            </label>
          </>
        ) : null}
        <Segments
          label="Datenreihe"
          options={[
            ["secure", "Sicherheit belegt"],
            ["research", "Forschung, alle"],
          ]}
          value={sample}
          onChange={(value) =>
            nav.set({ reihe: value === "secure" ? "" : value })
          }
        />
      </div>
      {valid ? (
        <Kept<Performance> polled={polled} what="Performance">
          {(data) => <Results data={data} sample={sample} />}
        </Kept>
      ) : (
        <div className="ck-state" role="status">
          Bitte Beginn und Ende wählen. Das Ende muss nach dem Beginn liegen.
        </div>
      )}
      <ResearchPart sample={sample} />
    </>
  );
}

const NONE = <span className="sr-muted">–</span>;

function range(value: Summary): string {
  const found = value.figures.interval;
  return found?.status === "COMPUTED"
    ? `${signed(found.low, 4)} bis ${signed(found.high, 4)}`
    : "nicht berechenbar";
}

function Results({ data, sample }: { data: Performance; sample: SampleId }) {
  const [shown, setShown] = useState<StrategyId>("A");
  if (!data.result)
    return (
      <div className="sr-empty">
        Für diesen Zeitraum gibt es noch keine Auswertung.
      </div>
    );
  const own = data.result.strategies;
  const curves = Object.fromEntries(
    STRATEGIES.map((id) => [id, own[id][sample]]),
  );
  const rows: [string, (value: Summary, id: StrategyId) => ReactNode][] = [
    ["Signale (eine je Gelegenheit)", (v) => v.signals],
    ["Qualifizierte Signale", (v) => v.qualified ?? 0],
    ["Hypothetische Einstiege", (v) => v.entered],
    ["Belegte Ausstiege", (v) => v.figures.positions],
    ["Ungelöste Positionen", (v) => v.unresolved],
    ["Trefferquote", (v) => share(v.figures.hit_rate)],
    [
      "Netto gesamt",
      (v) =>
        v.figures.net === undefined ? NONE : <Amount value={v.figures.net} />,
    ],
    [
      "Netto je Position",
      (v) => (v.expected === null ? NONE : <Amount value={v.expected} />),
    ],
    ["Median", (v) => signed(v.figures.median, 4)],
    ["Profit-Faktor", (v) => ratio(v.figures.profit_factor)],
    ["Größter Rückgang", (v) => sol(v.figures.max_drawdown, 4)],
    ["Mittlere Haltedauer", (v) => span(v.figures.hold_mean)],
    [
      "Kosten gesamt",
      (v) =>
        v.figures.gross === undefined || v.figures.net === undefined
          ? NONE
          : sol(v.figures.gross - v.figures.net, 4),
    ],
    ["Unsicherheit je Position (90 %)", range],
    ["Ungelöste als Totalverlust gerechnet", (v) => signed(v.conservative, 4)],
    ["Nötige Stichprobe", (v) => v.needed ?? NONE],
    [
      "Vorwärtsprüfung",
      (_, id) => data.stage_names[data.stages[id]?.stage] ?? "nicht bewertet",
    ],
  ];
  return (
    <>
      {data.result.truncated ? (
        <div className="ck-state" role="status">
          <strong>Nicht vollständig.</strong> Der gewählte Zeitraum enthält mehr
          Signale, als hier auf einmal gerechnet werden. Bitte einen kürzeren
          Zeitraum oder „Gesamt“ wählen.
        </div>
      ) : null}
      <Box
        title="Fünf Strategien im Vergleich"
        aside={
          <span className="sr-muted">
            {data.result.from
              ? `${stamp(data.result.from)} bis ${stamp(data.result.until)}`
              : "keine Signale im Zeitraum"}
          </span>
        }
      >
        <div className="ck-table-wrap si-compare">
          <table>
            <caption className="ck-sr">Kennzahlen je Strategie</caption>
            <thead>
              <tr>
                <th scope="col">Kennzahl</th>
                {STRATEGIES.map((id) => (
                  <th key={id} scope="col" className="ck-num">
                    <StrategyMark id={id} />
                    <small>{STRATEGY[id].name}</small>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map(([text, read]) => (
                <tr key={text}>
                  <th scope="row">{text}</th>
                  {STRATEGIES.map((id) => (
                    <td key={id} className="ck-num">
                      {read(own[id][sample], id)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="sr-muted">
          {data.samples[sample]}. Werte in SOL bei 0,10 SOL Einsatz, 30 s
          Verzögerung, Ausstieg nach 1 min, Standardkosten. Hypothetisch. Die
          Strategien sind unabhängige Rechnungen und werden nicht addiert.
        </p>
      </Box>
      <div className="si-two">
        <Box title="Summe der belegten Ergebnisse">
          <Curves curves={curves} value="net" />
        </Box>
        <Box title="Rückgang vom Höchststand">
          <Curves curves={curves} value="drawdown" />
        </Box>
      </div>
      <Box
        title="Verteilung der Ergebnisse je Position"
        aside={<Pick value={shown} onChange={setShown} />}
      >
        <Distribution
          rows={own[shown][sample].distribution ?? []}
          color={STRATEGY[shown].color}
        />
      </Box>
    </>
  );
}

function Pick({
  value,
  onChange,
}: {
  value: StrategyId;
  onChange: (id: StrategyId) => void;
}) {
  return (
    <Segments
      label="Strategie"
      options={STRATEGIES.map((id) => [id, id] as const)}
      value={value}
      onChange={onChange}
    />
  );
}

export function valueText(row: GridRow, exits: Record<string, string>): string {
  if (row.factor === "delay") return `${row.value} s`;
  if (row.factor === "size") return `${sol(Number(row.value), 2)} SOL`;
  if (row.factor === "exit")
    return exits[String(row.value)] ?? String(row.value);
  return (
    {
      none: "vor Kosten",
      standard: "Standard",
      stress: "erhöht",
      adverse: "ungünstig",
    }[String(row.value)] ?? String(row.value)
  );
}

export function Bars({
  rows,
}: {
  rows: {
    key: string;
    text: string;
    positions: number;
    mean: number | null;
    extra?: string;
  }[];
}) {
  const most = Math.max(...rows.map((row) => Math.abs(row.mean ?? 0)), 1);
  return (
    <ul className="si-bars">
      {rows.map((row) => (
        <li key={row.key}>
          <span>{row.text}</span>
          <span className="si-bar" aria-hidden="true">
            {row.mean === null ? null : (
              <i
                data-tone={row.mean > 0 ? "up" : "down"}
                style={{ width: `${(Math.abs(row.mean) / most) * 50}%` }}
              />
            )}
          </span>
          <b>{row.mean === null ? "–" : signed(row.mean, 4)}</b>
          <small>
            {row.positions} belegt{row.extra ?? ""}
          </small>
        </li>
      ))}
    </ul>
  );
}

export const FACTORS = [
  ["delay", "Verzögerung"],
  ["size", "Positionsgröße"],
  ["exit", "Haltedauer und Ausstieg"],
  ["cost", "Kosten"],
] as const;
const LABELS: Record<string, string> = {
  INTERESTING: "interessant, nicht belegt",
  TOO_FEW_CASES: "zu wenige Fälle",
  STATISTICALLY_QUALIFIED: "statistisch qualifiziert, nicht validiert",
  FOLLOWING_LOSES: "Nachahmen verlor",
  NOT_CONFIRMED: "nicht bestätigt",
};
export const PREFER: Record<string, string> = {
  UNDER_1H: "unter 1 h",
  UNDER_24H: "unter 24 h",
  OLDER: "ab 24 h",
  UNDER_5_SOL: "unter 5 SOL",
  UNDER_20_SOL: "5 bis 20 SOL",
  UNDER_50_SOL: "20 bis 50 SOL",
  DEEPER: "ab 50 SOL",
  NO_PREFERENCE: "keine",
  UNKNOWN: "unbekannt",
  STABLE_POSITIVE: "beide Hälften positiv",
  STABLE_NEGATIVE: "beide Hälften negativ",
  CHANGING: "wechselnd",
};
export const prefer = (value: Preference | undefined) =>
  value ? (PREFER[value.value] ?? value.value) : "unbekannt";

const MINUTES: Record<string, string> = {
  "60": "1 min",
  "180": "3 min",
  "300": "5 min",
  "600": "10 min",
  "900": "15 min",
};
const grid = /^B(\d+)_(\d+)_(\w+)$/;

// The rules of B with every required number of buyers, window and way to count the
// conspicuous group. Looking at all of them is why none may be picked afterwards.
function Consensus({
  rows,
  modes,
}: {
  rows: NonNullable<Research["deep"]>["grid"];
  modes: Record<string, string>;
}) {
  return (
    <Box title="Konsensregeln der Strategie B im Raster">
      <details>
        <summary>
          {rows.length} Varianten,{" "}
          {rows.filter((x) => (x.low ?? -1) > 0).length} mit Untergrenze über
          null
        </summary>
        <div className="ck-table-wrap ck-stacked">
          <table>
            <thead>
              <tr>
                <th scope="col">Käufer</th>
                <th scope="col">Fenster</th>
                <th scope="col">Zählweise</th>
                <th scope="col" className="ck-num">
                  Signale
                </th>
                <th scope="col" className="ck-num">
                  Belegt
                </th>
                <th scope="col" className="ck-num">
                  Netto je Position
                </th>
                <th scope="col" className="ck-num">
                  Untergrenze (90 %)
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const [, buyers, window, mode] = grid.exec(row.variant) ?? [];
                return (
                  <tr key={row.variant}>
                    <td data-label="Käufer">{buyers ?? row.variant}</td>
                    <td data-label="Fenster">
                      {MINUTES[window ?? ""] ?? window ?? "–"}
                    </td>
                    <td data-label="Zählweise">
                      {modes[mode ?? ""] ?? mode ?? "–"}
                    </td>
                    <td data-label="Signale" className="ck-num">
                      {row.signals}
                    </td>
                    <td data-label="Belegt" className="ck-num">
                      {row.positions}
                    </td>
                    <td data-label="Netto je Position" className="ck-num">
                      <Amount value={row.mean} />
                    </td>
                    <td data-label="Untergrenze" className="ck-num">
                      {signed(row.low, 4)}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </details>
      <p className="sr-muted">
        Explorativ, Forschungsreihe ohne Sicherheitsnachweis. Welche Wallets
        zusammengehören, folgt hier aus den heute bekannten Hinweisen, nicht aus
        denen zum Zeitpunkt des Signals. Das Raster taugt deshalb zum Vergleich
        der Zählweisen, nicht als Nachweis.
      </p>
    </Box>
  );
}

const PART: Record<string, string> = {
  market: "Marktqualität",
  wallets: "Wallet-Qualität",
  consensus: "Unabhängiger Konsens",
  confirmation: "Marktbestätigung",
  history: "Strategiehistorie",
  reward: "Chance und Risiko",
  execution: "Kosten und Ausführung",
};

// Does the score order results at all, and which part adds to it?
function Ablation({ rows }: { rows: NonNullable<Research["ablation"]> }) {
  const [shown, setShown] = useState<StrategyId>("A");
  const own = rows[shown];
  return (
    <Box
      title="Trennt der Score gute von schlechten Fällen?"
      aside={<Pick value={shown} onChange={setShown} />}
    >
      {!own || own.score === null ? (
        <div className="sr-empty">
          Zu wenige belegte Fälle für diese Strategie.
        </div>
      ) : (
        <>
          <p>
            Zusammenhang zwischen Score und späterem Netto:{" "}
            <b>{decimal(own.score, 2)}</b> aus {own.cases} Fällen. 1 wäre eine
            perfekte Ordnung, 0 keine, negativ eine verkehrte.
          </p>
          <div className="ck-table-wrap ck-stacked">
            <table>
              <thead>
                <tr>
                  <th scope="col">Komponente</th>
                  <th scope="col" className="ck-num">
                    Allein
                  </th>
                  <th scope="col" className="ck-num">
                    Score ohne sie
                  </th>
                  <th scope="col" className="ck-num">
                    Beitrag
                  </th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(own.components).map(([key, row]) => (
                  <tr key={key}>
                    <td data-label="Komponente">{PART[key] ?? key}</td>
                    <td data-label="Allein" className="ck-num">
                      {decimal(row.alone, 2)}
                    </td>
                    <td data-label="Score ohne sie" className="ck-num">
                      {decimal(row.without, 2)}
                    </td>
                    <td data-label="Beitrag" className="ck-num">
                      {decimal(row.gain, 2)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      <p className="sr-muted">
        Explorativ. Die Gewichte des Scores werden daraus nicht nachträglich
        angepasst.
      </p>
    </Box>
  );
}

function ResearchPart({ sample }: { sample: SampleId }) {
  const polled = useLive<Answer<Research>>(signalPath("research"));
  const [shown, setShown] = useState<StrategyId>("A");
  const [factor, setFactor] = useState<(typeof FACTORS)[number][0]>("delay");
  return (
    <Kept<Research> polled={polled} what="Vergleiche">
      {(data) => {
        if (!data.deep)
          return (
            <div className="sr-empty">
              Noch keine Vergleichsrechnung gespeichert.
            </div>
          );
        const own = data.deep.strategies[shown][sample];
        const names: Record<string, string> = Object.fromEntries(
          Object.entries(data.deep.baselines).map(([key, value]) => [
            key,
            value.name,
          ]),
        );
        for (const id of STRATEGIES) names[id] = `${id} ${STRATEGY[id].name}`;
        const books = data.books?.[sample];
        return (
          <>
            <Box
              title="Wovon das Ergebnis abhängt"
              aside={<Pick value={shown} onChange={setShown} />}
            >
              <Segments
                label="Einflussgröße"
                options={FACTORS}
                value={factor}
                onChange={setFactor}
              />
              <Bars
                rows={own.grid
                  .filter((row) => row.factor === factor)
                  .map((row) => ({
                    key: row.name,
                    text: `${valueText(row, data.exits)}${row.primary ? " (Hauptrechnung)" : ""}`,
                    positions: row.positions,
                    mean: row.mean,
                    extra: row.unresolved
                      ? `, ${row.unresolved} ungeklärt`
                      : "",
                  }))}
              />
              <h3>Nach Marktklasse</h3>
              {own.by_class.length === 0 ? (
                <div className="sr-empty">Keine Fälle.</div>
              ) : (
                <Bars
                  rows={own.by_class.map((row) => ({
                    key: row.value,
                    text: CLASSES[row.value] ?? row.value,
                    positions: row.positions,
                    mean: row.mean,
                  }))}
                />
              )}
              <p className="sr-muted">
                Gesamter Bestand, Netto je Position in SOL. Nur die
                Hauptrechnung war vorab festgelegt; alles andere ist explorativ
                und kein Grund, eine Regel nachträglich zu wählen.
              </p>
            </Box>
            <Box title="Gegen einfache Vergleichsregeln">
              <div className="ck-table-wrap ck-stacked">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">Regel</th>
                      <th scope="col" className="ck-num">
                        Belegt
                      </th>
                      <th scope="col" className="ck-num">
                        Netto je Position
                      </th>
                      <th scope="col" className="ck-num">
                        Unsicherheit (90 %)
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(data.deep.baselines).map(([key, row]) => (
                      <tr key={key}>
                        <td data-label="Regel">
                          {row.name} <small>{row.rule}</small>
                        </td>
                        <td data-label="Belegt" className="ck-num">
                          {row[sample].figures.positions}
                        </td>
                        <td data-label="Netto je Position" className="ck-num">
                          {key === "NONE" ? (
                            "0,0000 SOL"
                          ) : (
                            <Amount value={row[sample].expected} />
                          )}
                        </td>
                        <td data-label="Unsicherheit" className="ck-num">
                          {key === "NONE" ? "–" : range(row[sample])}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <details>
                <summary>
                  Direkte Unterschiede (
                  {sample === "secure" ? "Sicherheit belegt" : "Forschung"})
                </summary>
                <div className="ck-table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">Vergleich</th>
                        <th scope="col" className="ck-num">
                          Unterschied
                        </th>
                        <th scope="col" className="ck-num">
                          Unsicherheit
                        </th>
                        <th scope="col">Nach Mehrfachtest</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.deep.comparisons
                        .filter((row) => row.sample === sample)
                        .map((row) => (
                          <tr key={`${row.left}-${row.right}`}>
                            <td>
                              {names[row.left] ?? row.left} gegen{" "}
                              {names[row.right] ?? row.right}
                            </td>
                            <td className="ck-num">
                              {signed(row.observed ?? null, 4)}
                            </td>
                            <td className="ck-num">
                              {row.status === "COMPUTED"
                                ? `${signed(row.low, 4)} bis ${signed(row.high, 4)}`
                                : "nicht berechenbar"}
                            </td>
                            <td>
                              {row.survives_correction
                                ? "bleibt auffällig"
                                : "nicht gesichert"}
                            </td>
                          </tr>
                        ))}
                    </tbody>
                  </table>
                </div>
                <p className="sr-muted">
                  Besser als eine schlechte Regel heißt nicht profitabel.
                </p>
              </details>
              <p className="sr-muted">
                Gesamter Bestand, unabhängig vom Zeitraum oben.
              </p>
            </Box>
            <Consensus rows={data.deep.grid} modes={data.modes} />
            {data.ablation ? <Ablation rows={data.ablation} /> : null}
            {books ? (
              <Box title="Virtuelle Bücher">
                <div className="ck-table-wrap ck-stacked">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">Buch</th>
                        <th scope="col" className="ck-num">
                          Einstiege
                        </th>
                        <th scope="col" className="ck-num">
                          Belegt beendet
                        </th>
                        <th scope="col" className="ck-num">
                          Realisiert
                        </th>
                        <th scope="col" className="ck-num">
                          Größter Rückgang
                        </th>
                        <th scope="col" className="ck-num">
                          Gebunden, ungeklärt
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {[...STRATEGIES, "ALL" as const].map((id) => {
                        const book = books[id];
                        return (
                          <tr key={id}>
                            <td data-label="Buch">
                              {id === "ALL" ? (
                                <b>Gesamtportfolio (eigene Simulation)</b>
                              ) : (
                                <StrategyText id={id} />
                              )}
                            </td>
                            <td data-label="Einstiege" className="ck-num">
                              {book.entries}
                            </td>
                            <td data-label="Belegt beendet" className="ck-num">
                              {book.closed}
                            </td>
                            <td data-label="Realisiert" className="ck-num">
                              {book.realised === null ? (
                                "–"
                              ) : (
                                <Amount value={book.realised} />
                              )}
                            </td>
                            <td
                              data-label="Größter Rückgang"
                              className="ck-num"
                            >
                              {sol(book.drawdown, 4)}
                            </td>
                            <td data-label="Gebunden" className="ck-num">
                              {sol(book.unresolved_capital ?? 0, 2)}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
                <p className="sr-muted">
                  Gesamter Bestand, unabhängig vom Zeitraum oben. Je Buch 1 SOL
                  Startkapital und höchstens 10 offene Positionen.
                  {sample === "secure"
                    ? " In dieser Reihe zählen nur Signale, die alle Prüfungen bestanden haben."
                    : ""}{" "}
                  Das Gesamtportfolio ist eine eigene Rechnung, nicht die Summe.
                </p>
              </Box>
            ) : null}
            <Box title="Gefolgte Wallets (Strategie A)">
              {data.wallets && data.wallets.length > 0 ? (
                <div className="ck-table-wrap ck-stacked">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">Wallet</th>
                        <th scope="col" className="ck-num">
                          Fälle
                        </th>
                        <th scope="col" className="ck-num">
                          Nachahmer netto je Fall
                        </th>
                        <th scope="col">Einordnung</th>
                        <th scope="col" className="ck-num">
                          Eigene Positionen
                        </th>
                        <th scope="col">Bevorzugt Liquidität</th>
                        <th scope="col">Bevorzugt Alter</th>
                        <th scope="col" className="ck-num">
                          Hält typisch
                        </th>
                        <th scope="col">Eigene Ergebnisse</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.wallets.slice(0, 25).map((row) => (
                        <tr key={row.address}>
                          <td data-label="Wallet">
                            <Link
                              className="sr-mono"
                              title={row.address}
                              href={`/solana/wallets?wallet=${row.address}&zurueck=${encodeURIComponent("/solana/signal-intelligence?ansicht=performance")}`}
                            >
                              {short(row.address)}
                            </Link>
                          </td>
                          <td data-label="Fälle" className="ck-num">
                            {row.positions}
                          </td>
                          <td
                            data-label="Nachahmer netto je Fall"
                            className="ck-num"
                          >
                            <Amount value={row.mean} />
                          </td>
                          <td data-label="Einordnung">
                            {LABELS[row.label] ?? row.label}
                          </td>
                          <td data-label="Eigene Positionen" className="ck-num">
                            {row.profile?.positions ?? "–"}
                          </td>
                          <td data-label="Bevorzugt Liquidität">
                            {prefer(row.profile?.liquidity)}
                          </td>
                          <td data-label="Bevorzugt Alter">
                            {prefer(row.profile?.age)}
                          </td>
                          <td data-label="Hält typisch" className="ck-num">
                            {span(row.profile?.hold)}
                          </td>
                          <td data-label="Eigene Ergebnisse">
                            {PREFER[row.profile?.stability ?? "UNKNOWN"]}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="sr-empty">
                  Keine Wallet mit belegtem Vergleichsfall.
                </div>
              )}
              <p className="sr-muted">
                Unter 10 Fällen bleibt jede Vorliebe „unbekannt“. Was eine
                Wallet selbst verdient, bekommt ein Nachahmer nicht: Er kommt
                später und zahlt eigene Kosten.
              </p>
            </Box>
          </>
        );
      }}
    </Kept>
  );
}
