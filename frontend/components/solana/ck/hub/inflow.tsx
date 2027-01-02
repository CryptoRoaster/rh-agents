"use client";
import { useState } from "react";
import { num } from "@/lib/cockpit";
import { span } from "@/lib/signals";
import { share } from "@/lib/strategy";
import {
  BUCKET,
  CAUSE,
  clockTime,
  dayTime,
  hubPath,
  type Bucket,
  type Inflow as InflowData,
  type Part,
} from "@/lib/intelligence";
import { Box, Segments } from "../strategy/parts";
import { useLive } from "../signals/parts";
import { Shown, Source } from "./parts";

const HOURS = [
  ["2", "2 h"],
  ["6", "6 h"],
  ["24", "24 h"],
] as const;
type Hours = (typeof HOURS)[number][0];

export function InflowBox() {
  const [hours, setHours] = useState<Hours>("24");
  const polled = useLive<Part<InflowData>>(hubPath("inflow", { hours }));
  return (
    <Box
      title="Dateneingang"
      aside={
        <Segments
          label="Zeitraum des Dateneingangs"
          options={HOURS}
          value={hours}
          onChange={setHours}
        />
      }
    >
      <Shown
        polled={polled}
        what="Dateneingang"
        fits={(x) => !x.available || String(x.hours) === hours}
      >
        {(part) => (
          <Source part={part} what="Dateneingang">
            {(data) => <Inflow key={data.hours} data={data} />}
          </Source>
        )}
      </Shown>
    </Box>
  );
}

// A round number at or above the highest bar.
export function ceiling(value: number): number {
  if (value <= 4) return 4;
  const step = 10 ** Math.floor(Math.log10(value));
  const found = [1, 2, 4, 5, 8, 10].find((n) => n * step >= value) ?? 10;
  return found * step;
}

function told(bucket: Bucket): string {
  if (bucket.trades === null) return BUCKET[bucket.state];
  const seen =
    bucket.covered < bucket.seconds
      ? `, beobachtet ${span(bucket.covered)} von ${span(bucket.seconds)}`
      : "";
  return `${num(bucket.trades)} Trades, ${num(bucket.wallets ?? 0)} neue Wallets${seen}`;
}

function Inflow({ data }: { data: InflowData }) {
  const [at, setAt] = useState<number | null>(null);
  const { buckets } = data;
  const top = ceiling(Math.max(0, ...buckets.map((x) => x.trades ?? 0)));
  const chosen = at === null ? null : (buckets[at] ?? null);
  const minutes = data.bucket_seconds / 60;
  const end = (bucket: Bucket) =>
    new Date(Date.parse(bucket.at) + bucket.seconds * 1_000).toISOString();
  const label = (bucket: Bucket) =>
    `${dayTime(bucket.at)} bis ${clockTime(end(bucket))}: ${told(bucket)}`;
  const ticks = [0, 0.25, 0.5, 0.75].map(
    (part) => buckets[Math.floor(part * buckets.length)],
  );
  const paused = data.gaps.filter((gap) => gap.cause === "HOURLY_BUDGET");
  const other = data.gaps.filter((gap) => gap.cause !== "HOURLY_BUDGET");
  const last = data.gaps[data.gaps.length - 1];
  return (
    <>
      <div
        className="hb-chart"
        role="group"
        tabIndex={0}
        aria-label={`Trades je ${minutes} Minuten, letzte ${data.hours} Stunden. Pfeiltasten wählen ein Intervall.`}
        onKeyDown={(event) => {
          const step =
            event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
          if (!step) return;
          event.preventDefault();
          setAt((now) =>
            Math.max(
              0,
              Math.min(buckets.length - 1, (now ?? buckets.length) + step),
            ),
          );
        }}
        onPointerLeave={() => setAt(null)}
        onBlur={() => setAt(null)}
      >
        <div className="hb-scale" aria-hidden="true">
          <span>{num(top)}</span>
          <span>{num(top / 2)}</span>
          <span>0</span>
        </div>
        <div className="hb-bars">
          {buckets.map((bucket, index) => (
            <span
              key={bucket.at}
              data-state={bucket.state}
              data-part={
                bucket.trades !== null && bucket.covered < bucket.seconds
                  ? ""
                  : undefined
              }
              data-on={index === at ? "" : undefined}
              onPointerEnter={() => setAt(index)}
              onPointerDown={() => setAt(index)}
            >
              {bucket.trades ? (
                <i style={{ height: `${(bucket.trades / top) * 100}%` }} />
              ) : null}
            </span>
          ))}
          {chosen && at !== null ? (
            <div
              className="hb-tip"
              data-side={at > buckets.length / 2 ? "left" : "right"}
              style={{ left: `${((at + 0.5) / buckets.length) * 100}%` }}
            >
              <b>
                {dayTime(chosen.at)} bis {clockTime(end(chosen))}
              </b>
              <span>{told(chosen)}</span>
              <span>{num(chosen.launches)} neue Märkte gemeldet</span>
            </div>
          ) : null}
        </div>
        <div className="hb-times" aria-hidden="true">
          {ticks.map((bucket, index) =>
            bucket ? <span key={index}>{clockTime(bucket.at)}</span> : null,
          )}
          <span>{clockTime(data.until)}</span>
        </div>
      </div>
      <p className="ck-sr" aria-live="polite">
        {chosen ? label(chosen) : ""}
      </p>
      <div className="hb-key">
        <span>
          <i data-key="bar" /> Trades je {minutes} min
        </span>
        <span>
          <i data-key="part" /> nur teilweise beobachtet
        </span>
        <span>
          <i data-key="gap" /> nicht beobachtet
        </span>
      </div>
      <dl className="hb-facts">
        <div>
          <dt>Trades gesamt</dt>
          <dd>{num(data.total)}</dd>
        </div>
        <div>
          <dt>Je {minutes} min Beobachtung</dt>
          <dd title="Trades geteilt durch die beobachtete Zeit">
            {data.mean === null ? "nicht belegt" : num(Math.round(data.mean))}
          </dd>
        </div>
        <div>
          <dt>Spitze</dt>
          <dd>
            {data.peak ? (
              <>
                {num(data.peak.trades)}{" "}
                <small>{clockTime(data.peak.at)} Uhr</small>
              </>
            ) : (
              "–"
            )}
          </dd>
        </div>
        <div>
          <dt>Neue Wallets</dt>
          <dd>{num(data.wallets_new)}</dd>
        </div>
        <div>
          <dt>Letzter Trade</dt>
          <dd>
            {data.last_trade_at
              ? `vor ${span((Date.parse(data.until) - Date.parse(data.last_trade_at)) / 1_000)}`
              : "keiner"}
          </dd>
        </div>
        <div>
          <dt>Beobachtet</dt>
          <dd>{share(data.observed_share, 0)} der Zeit</dd>
        </div>
      </dl>
      <p className="sr-muted">
        {data.gaps.length === 0
          ? "Keine Beobachtungslücke ab 3 Minuten in diesem Zeitraum. "
          : `${num(paused.length)} Budgetpausen, ${num(other.length)} andere Lücken. `}
        {last?.open
          ? `Zurzeit nicht beobachtet: ${CAUSE[last.cause] ?? last.cause}. `
          : ""}
      </p>
      <details className="hb-table">
        <summary>Als Tabelle, mit Lesehilfe</summary>
        <p className="sr-muted">
          In Lücken ist unbekannt, was gehandelt wurde; sie zählen weder als
          Null noch im Durchschnitt.
          {data.history_imported > 0
            ? ` Nachgeladene Historie (${num(data.history_imported)} Trades) ist nicht enthalten.`
            : ""}
        </p>
        <div className="ck-table-wrap">
          <table>
            <thead>
              <tr>
                <th scope="col">Beginn</th>
                <th scope="col">Zustand</th>
                <th scope="col" className="ck-num">
                  Trades
                </th>
                <th scope="col" className="ck-num">
                  Beobachtet
                </th>
              </tr>
            </thead>
            <tbody>
              {buckets.map((bucket) => (
                <tr key={bucket.at}>
                  <td>{dayTime(bucket.at)}</td>
                  <td>{BUCKET[bucket.state]}</td>
                  <td className="ck-num">
                    {bucket.trades === null ? "unbekannt" : num(bucket.trades)}
                  </td>
                  <td className="ck-num">{span(bucket.covered)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </>
  );
}
