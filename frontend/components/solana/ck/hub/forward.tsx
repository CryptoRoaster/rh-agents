"use client";
import { num } from "@/lib/cockpit";
import { STRATEGIES } from "@/lib/signals";
import { code } from "@/lib/strategy";
import {
  awayText,
  dayTime,
  hubPath,
  type Forward,
  type Look,
} from "@/lib/intelligence";
import { StrategyMark, useLive } from "../signals/parts";
import { Section } from "./operations";
import { Shown, State, type Tone } from "./parts";

const STATE: Record<string, [Tone, string]> = {
  OBSERVING: ["off", "Zeitraum läuft"],
  WAITING_FOR_EXITS: ["wait", "Wartet auf Ausstiege"],
  WAITING_FOR_MARKETS: ["warn", "Wartet auf Märkte"],
  DUE: ["wait", "Fällig"],
  TAKEN: ["ok", "Ausgewertet"],
};
const PLANNED = (hours: number) =>
  hours % 24 === 0
    ? hours === 24
      ? "24 h"
      : `${hours / 24} Tage`
    : `${hours} h`;

const groupName = (look: Look) =>
  look.group.startsWith("wi-exit")
    ? "Exit-Vergleich"
    : look.group.startsWith("wi-research")
      ? "Strategieforschung"
      : "Signalregel";

export function ForwardBox() {
  const polled = useLive<Forward>(hubPath("forward"));
  return (
    <Section id="termine" title="Vorwärtsprüfung und Prüftermine">
      <Shown polled={polled} what="Prüftermine">
        {(data) => <Looks data={data} />}
      </Shown>
    </Section>
  );
}

export function Looks({ data }: { data: Forward }) {
  const { next } = data;
  return (
    <>
      {Object.entries(data.missing).map(([name, reason]) => (
        <p key={name} className="sr-muted" role="status">
          {name === "signals"
            ? "Prüfungen von D und E"
            : "Prüfungen von A bis C"}{" "}
          fehlen hier. {awayText(reason)}
        </p>
      ))}
      {next ? (
        <p>
          <b>
            Nächste Prüfung: {next.strategies.join(", ")} nach{" "}
            {PLANNED(next.hours)}, frühestens {dayTime(next.earliest_at)} Uhr.
          </b>
        </p>
      ) : null}
      {data.looks.length === 0 ? (
        <div className="sr-empty">Noch keine Hypothese eingefroren.</div>
      ) : (
        <div className="ck-table-wrap ck-stacked">
          <table>
            <thead>
              <tr>
                <th scope="col">Prüfung</th>
                <th scope="col">Eingefroren</th>
                <th scope="col">Zeitraum endet</th>
                <th scope="col">Frühestens</th>
                <th scope="col">Zustand</th>
                <th scope="col">Ausgewertet</th>
                <th scope="col">Ergebnis</th>
              </tr>
            </thead>
            <tbody>
              {data.looks.map((look) => (
                <Row key={`${look.group}:${look.hours}`} look={look} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="sr-muted">
        Das Ende des Zeitraums ist nicht der Prüftermin: zuerst müssen die
        letzten hypothetischen Ausstiege feststehen. Fehlen einzelne Märkte,
        wartet die Prüfung höchstens{" "}
        {num(data.settling.patience_seconds / 3_600)} Stunden länger. Jedes
        Ergebnis wird einmal gespeichert und nicht neu bewertet.
      </p>
    </>
  );
}

function Row({ look }: { look: Look }) {
  const [tone, text] = STATE[look.state] ?? ["off", look.state];
  const verdicts = Object.entries(look.verdicts);
  return (
    <tr>
      <td data-label="Prüfung">
        <span className="hb-marks">
          {STRATEGIES.filter((id) => look.strategies.includes(id)).map((id) => (
            <StrategyMark key={id} id={id} />
          ))}
          <b>{PLANNED(look.hours)}</b>
        </span>
        <small>{groupName(look)}</small>
      </td>
      <td data-label="Eingefroren">{dayTime(look.frozen_at)}</td>
      <td data-label="Zeitraum endet">{dayTime(look.window_until)}</td>
      <td data-label="Frühestens">{dayTime(look.earliest_at)}</td>
      <td data-label="Zustand">
        <State tone={tone}>{text}</State>
        {look.missing_markets > 0 && look.state !== "TAKEN" ? (
          <small>{num(look.missing_markets)} Märkte nicht berechnet</small>
        ) : null}
      </td>
      <td data-label="Ausgewertet">
        {look.evaluated_at ? dayTime(look.evaluated_at) : "noch nicht"}
      </td>
      <td data-label="Ergebnis">
        {verdicts.length === 0
          ? "–"
          : verdicts.map(([key, verdict]) => (
              <span key={key} className="hb-verdict">
                {key}: {code(verdict)}
              </span>
            ))}
      </td>
    </tr>
  );
}
