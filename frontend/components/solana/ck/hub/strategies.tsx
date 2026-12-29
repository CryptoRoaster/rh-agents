"use client";
import { useState } from "react";
import Link from "next/link";
import { num } from "@/lib/cockpit";
import { share, signed } from "@/lib/strategy";
import {
  signalPath,
  signalsHref,
  STRATEGIES,
  type Answer,
  type Methodology,
  type Research,
  type StrategyId,
} from "@/lib/signals";
import {
  awayText,
  dayTime,
  hubPath,
  type Book,
  type Criterion,
  type Forward,
  type Hub,
  type StrategyRow,
} from "@/lib/intelligence";
import { Money, Segments } from "../strategy/parts";
import { Kept, StrategyMark, useLive } from "../signals/parts";
import { Bars, FACTORS, valueText } from "../signals/performance";
import { Section } from "./operations";
import { Meter, Shown, Source } from "./parts";

// The five strategies as Signal Intelligence follows them. What was explored and what
// is tested ahead stand apart: only qualified signals after the freeze count there.

export function FiveStrategies({
  value,
  onChange,
}: {
  value: string;
  onChange: (value: StrategyId) => void;
}) {
  const polled = useLive<Hub>(hubPath(""));
  const chosen = STRATEGIES.find((id) => id === value) ?? "A";
  return (
    <Section
      id="strategien"
      title="Fünf Strategien"
      aside={
        <Segments
          label="Strategie"
          options={STRATEGIES.map((id) => [id, id] as const)}
          value={chosen}
          onChange={onChange}
        />
      }
    >
      <Shown polled={polled} what="Strategien">
        {(hub) => (
          <Source part={hub.strategies} what="Strategien">
            {(data) => {
              const row = data.items.find((item) => item.key === chosen);
              return row ? (
                <One key={chosen} row={row} forward={hub.forward} />
              ) : null;
            }}
          </Source>
        )}
      </Shown>
    </Section>
  );
}

const DE = new Set(["age", "steps", "hours", "groups", "positive", "volume"]);

function One({ row, forward }: { row: StrategyRow; forward: Forward }) {
  const method = useLive<Methodology>(signalPath("methodology"), null);
  const { counts } = row;
  // Checks only the established-market strategies D and E have are named as such.
  const own = row.key === "D" || row.key === "E";
  return (
    <div className="hb hb-strategy">
      <div>
        <p className="hb-signal">
          <StrategyMark id={row.key} /> <b>{row.name}</b>
        </p>
        <p>Auslöser: {row.rule}.</p>
        <h3>Kandidaten</h3>
        <dl className="hb-list">
          <Fact name="Gesamt" value={counts.total} />
          <Fact name="Live aufgezeichnet" value={counts.live} />
          <Fact
            name="Nachträglich rekonstruiert"
            value={counts.reconstructed}
          />
          <Fact name="Nach dem Einfrieren" value={counts.forward} />
          <Fact name="Qualifiziert" value={counts.qualified} />
          <Fact name="Abgelehnt" value={counts.rejected} />
          <Fact name="Abgelaufen" value={counts.expired} />
        </dl>
        <h3>Entscheidende Gründe</h3>
        {row.reasons.length === 0 ? (
          <p className="sr-muted">Keine Ablehnung aufgezeichnet.</p>
        ) : (
          <dl className="hb-list">
            {row.reasons.map((reason) => (
              <div key={reason.text}>
                <dt>
                  {reason.key ? (
                    <Link
                      href={signalsHref({
                        strategy: row.key,
                        reason: reason.key,
                      })}
                    >
                      {reason.text}
                    </Link>
                  ) : (
                    reason.text
                  )}
                </dt>
                <dd>{num(reason.signals)}</dd>
              </div>
            ))}
          </dl>
        )}
        <details className="hb-table">
          <summary>Pflichtprüfungen</summary>
          <Shown polled={method} what="Pflichtprüfungen">
            {(data) => (
              <ul>
                {Object.entries(data.gates)
                  .filter(([key]) => own || !DE.has(key))
                  .map(([key, name]) => (
                    <li key={key}>
                      <Link
                        href={signalsHref({ strategy: row.key, reason: key })}
                      >
                        {name}
                      </Link>
                    </li>
                  ))}
              </ul>
            )}
          </Shown>
          <p className="sr-muted">
            Jede anwendbare Prüfung muss bestanden sein. Ein hoher Score ersetzt
            keine.
          </p>
        </details>
      </div>
      <Explored row={row} />
      <Ahead row={row} forward={forward} />
    </div>
  );
}

function Fact({ name, value }: { name: string; value: number }) {
  return (
    <div>
      <dt>{name}</dt>
      <dd>{num(value)}</dd>
    </div>
  );
}

const LINES: [string, (book: Book) => React.ReactNode][] = [
  ["Abgeschlossen", (b) => num(b.closed ?? 0)],
  [
    "Unaufgelöst",
    (b) => `${num(b.unresolved ?? 0)} (${share(b.unresolved_share, 0)})`,
  ],
  ["Unabhängige Token", (b) => num(b.tokens ?? 0)],
  ["Beobachtungstage", (b) => num(b.days ?? 0)],
  ["Trefferquote", (b) => share(b.hit_rate, 0)],
  ["Netto, SOL", (b) => <Money value={b.net} digits={4} />],
  ["Je Position, SOL", (b) => <Money value={b.mean} digits={4} />],
  [
    "Unsicherheit (90 %)",
    (b) =>
      b.low === null
        ? "nicht berechenbar"
        : `${signed(b.low, 4)} bis ${signed(b.high, 4)}`,
  ],
  [
    "Netto ohne größten Gewinner",
    (b) => <Money value={b.without_top1} digits={4} />,
  ],
  [
    "Je Position, wenn Unaufgelöste Totalverlust wären",
    (b) => <Money value={b.conservative} digits={4} />,
  ],
  [
    "Anteil der größten Wallet-Gruppe an den Gewinnen",
    (b) => share(b.top_group_share, 0),
  ],
];

function Explored({ row }: { row: StrategyRow }) {
  const research = useLive<Answer<Research>>(signalPath("research"));
  const [factor, setFactor] = useState<(typeof FACTORS)[number][0]>("delay");
  const { secure, research: every } = row.books;
  return (
    <div>
      <h3>Explorativ: gesamter Bestand</h3>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Hypothetisch, nach Kosten</th>
              <th scope="col" className="ck-num">
                Sicherheit belegt
              </th>
              <th scope="col" className="ck-num">
                Alle Kandidaten
              </th>
            </tr>
          </thead>
          <tbody>
            {LINES.map(([name, cell]) => (
              <tr key={name}>
                <td>{name}</td>
                <td data-label="Sicherheit belegt" className="ck-num">
                  {secure ? cell(secure) : "–"}
                </td>
                <td data-label="Alle Kandidaten" className="ck-num">
                  {every ? cell(every) : "–"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <h3>Wovon das Ergebnis abhängt</h3>
      <Segments
        label="Einflussgröße"
        options={FACTORS}
        value={factor}
        onChange={setFactor}
      />
      <Kept<Research> polled={research} what="Varianten">
        {(data) =>
          data.deep ? (
            <Bars
              rows={data.deep.strategies[row.key].research.grid
                .filter((x) => x.factor === factor)
                .map((x) => ({
                  key: x.name,
                  text: `${valueText(x, data.exits)}${x.primary ? " (Musterfall)" : ""}`,
                  positions: x.positions,
                  mean: x.mean,
                  extra: x.unresolved ? `, ${num(x.unresolved)} ungeklärt` : "",
                }))}
            />
          ) : (
            <div className="sr-empty">Noch keine Variantenrechnung.</div>
          )
        }
      </Kept>
      <p className="sr-muted">
        Alle Kandidaten, Netto je Position in SOL. Vergleichsregeln, Raster und
        Ergebnisse ohne die auffällige Wallet-Gruppe:{" "}
        <Link href={signalsHref({ ansicht: "performance", strategy: row.key })}>
          Performance in Signal Intelligence
        </Link>
        .
      </p>
    </div>
  );
}

function shown(item: Criterion, value: number | null): string {
  if (value === null) return "–";
  return item.key === "unresolved" ? share(value, 0) : num(value);
}

function Ahead({ row, forward }: { row: StrategyRow; forward: Forward }) {
  const looks = forward.looks.filter((look) =>
    look.strategies.includes(row.key),
  );
  const next = looks.find((look) => look.state !== "TAKEN");
  const away = Object.values(forward.missing ?? {});
  return (
    <div>
      <h3>Vorwärtsprüfung: nur qualifizierte neue Signale</h3>
      <p>
        <b>{row.stage_name ?? "Nicht begonnen"}</b>
        <br />
        {row.frozen_at
          ? `Regel eingefroren ${dayTime(row.frozen_at)}`
          : "Regel nicht eingefroren"}
      </p>
      <ul className="hb-budget">
        {row.progress.forward.map((item) => (
          <li key={item.key}>
            <span>
              {item.name}
              <b>
                {shown(item, item.have)} / {shown(item, item.need)}
                {item.met ? " erfüllt" : ""}
              </b>
            </span>
            {item.key === "unresolved" ? null : (
              <Meter
                value={item.have === null ? null : item.have / item.need}
              />
            )}
          </li>
        ))}
      </ul>
      <p className="sr-muted">
        Jedes Kriterium zählt für sich. Dazu muss die untere Grenze des
        Ergebnisses über null liegen. Abgelehnte Live-Signale zählen nie als
        Vorwärtspositionen.
      </p>
      {away.length ? (
        <p className="sr-muted" role="status">
          Prüftermine unvollständig. {awayText(away[0])}
        </p>
      ) : null}
      {looks.length ? (
        <dl className="hb-list">
          {looks.map((look) => (
            <div key={`${look.group}:${look.hours}`}>
              <dt>
                Prüfung nach{" "}
                {look.hours === 24 ? "24 h" : `${look.hours / 24} Tagen`}
              </dt>
              <dd>
                {look.evaluated_at
                  ? `ausgewertet ${dayTime(look.evaluated_at)}`
                  : `frühestens ${dayTime(look.earliest_at)}`}
              </dd>
            </div>
          ))}
        </dl>
      ) : null}
      {next?.waiting_for ? (
        <p className="sr-muted">Offen: {next.waiting_for}.</p>
      ) : null}
      <p>
        <Link href="/solana/operations#termine">Alle Prüftermine</Link>
      </p>
    </div>
  );
}
