"use client";
import { useState } from "react";
import { num } from "@/lib/cockpit";
import { span, STRATEGY } from "@/lib/signals";
import {
  hubPath,
  type Latency,
  type LatencyRow,
  type Spread,
} from "@/lib/intelligence";
import { StrategyMark, useLive } from "../signals/parts";
import { Section } from "./operations";
import { Shown, Source } from "./parts";
import { HoursChoice } from "./quality";

const seconds = (value: number | null | undefined) =>
  value === null || value === undefined
    ? "–"
    : value < 10
      ? `${value.toLocaleString("de-DE", { maximumFractionDigits: 1 })} s`
      : span(value);

// The chain from the market event to the decision, each link on its own.
export function LatencyBox() {
  const [hours, setHours] = useState<"1" | "6" | "24" | "168">("24");
  const polled = useLive<Latency>(hubPath("latency", { hours }), 120_000);
  return (
    <Section
      id="verzoegerung"
      title="Verzögerungen"
      aside={<HoursChoice value={hours} onChange={setHours} />}
    >
      <Shown
        polled={polled}
        what="Verzögerungen"
        fits={(x) => String(x.hours) === hours}
      >
        {(data) => <Chain data={data} />}
      </Shown>
    </Section>
  );
}

function Line({
  name,
  value,
  note,
}: {
  name: string;
  value: Spread;
  note: string;
}) {
  return (
    <tr>
      <td data-label="Schritt">
        <b>{name}</b>
        <small>{note}</small>
      </td>
      <td data-label="Median" className="ck-num">
        {seconds(value.median)}
      </td>
      <td data-label="P95" className="ck-num">
        {seconds(value.p95)}
      </td>
      <td data-label="Maximum" className="ck-num">
        {seconds(value.max)}
      </td>
      <td data-label="Fälle" className="ck-num">
        {num(value.n)}
      </td>
    </tr>
  );
}

const STEPS: Record<string, string> = {
  known: "Eingang",
  research: "Auswertung (Strategy Research)",
  taken_over: "Übernahme",
  detected: "Erkennung",
  decision: "Entscheidung",
  total: "Ereignis bis Signal",
};

function Chain({ data }: { data: Latency }) {
  return (
    <>
      <Source part={data.capture} what="Erfassung">
        {(capture) => (
          <div className="ck-table-wrap ck-stacked">
            <table>
              <thead>
                <tr>
                  <th scope="col">Schritt</th>
                  <th scope="col" className="ck-num">
                    Median
                  </th>
                  <th scope="col" className="ck-num">
                    P95
                  </th>
                  <th scope="col" className="ck-num">
                    Maximum
                  </th>
                  <th scope="col" className="ck-num">
                    Fälle
                  </th>
                </tr>
              </thead>
              <tbody>
                <Line
                  name="Marktereignis bis Eingang"
                  note="Die Kette nennt nur ganze Sekunden"
                  value={capture.receipt}
                />
                <Line
                  name="Marktereignis bis Speicherung"
                  note={
                    capture.truncated
                      ? `neueste ${num(capture.trades)} Trades`
                      : "alle Trades des Zeitraums"
                  }
                  value={capture.storage}
                />
                <Line
                  name="Abstand der Strategieauswertungen"
                  note="A bis C warten auf den nächsten Lauf"
                  value={capture.research_every}
                />
              </tbody>
            </table>
          </div>
        )}
      </Source>
      <h3>Signale je Strategie</h3>
      <Source part={data.signals} what="Signale">
        {(signals) =>
          signals.rows.length === 0 ? (
            <div className="sr-empty">
              In diesem Zeitraum wurde kein Signal aufgezeichnet.
            </div>
          ) : (
            <Rows rows={signals.rows} modes={signals.modes} />
          )
        }
      </Source>
      <p className="sr-muted">
        LIVE heißt: höchstens {span(data.live_seconds)} nach dem Ereignis
        entschieden. Anzeige: nicht gemessen. {data.display.text}
      </p>
    </>
  );
}

function Rows({
  rows,
  modes,
}: {
  rows: LatencyRow[];
  modes: Record<string, string>;
}) {
  const steps = Object.keys(STEPS).filter((key) =>
    rows.some((row) => row.steps[key]?.n),
  );
  return (
    <div className="ck-table-wrap ck-stacked">
      <table>
        <thead>
          <tr>
            <th scope="col">Strategie</th>
            <th scope="col" className="ck-num">
              Signale
            </th>
            {steps.map((key) => (
              <th key={key} scope="col" className="ck-num">
                {STEPS[key]}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={`${row.strategy}:${row.mode}`}>
              <td data-label="Strategie">
                <span className="si-strategy">
                  <StrategyMark id={row.strategy} />{" "}
                  <span>
                    {STRATEGY[row.strategy].name}
                    <small>{modes[row.mode] ?? row.mode}</small>
                  </span>
                </span>
              </td>
              <td data-label="Signale" className="ck-num">
                {num(row.signals)}
              </td>
              {steps.map((key) => (
                <td key={key} data-label={STEPS[key]} className="ck-num">
                  {row.steps[key]?.n ? (
                    <>
                      {seconds(row.steps[key].median)}
                      <small>
                        P95 {seconds(row.steps[key].p95)}, max{" "}
                        {seconds(row.steps[key].max)}
                      </small>
                    </>
                  ) : (
                    "–"
                  )}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
