"use client";
import { useState } from "react";
import Link from "next/link";
import { num } from "@/lib/cockpit";
import { signalsHref, span } from "@/lib/signals";
import { share } from "@/lib/strategy";
import {
  CAUSE,
  clockTime,
  dayTime,
  FAILURE,
  hubPath,
  WATCH_END,
  type Metric,
  type Quality,
} from "@/lib/intelligence";
import { Segments } from "../strategy/parts";
import { useLive } from "../signals/parts";
import { Section } from "./operations";
import { Meter, Shown, Source } from "./parts";

const SPANS = [
  ["1", "1 h"],
  ["6", "6 h"],
  ["24", "24 h"],
  ["168", "7 Tage"],
] as const;
type Hours = (typeof SPANS)[number][0];

export function HoursChoice({
  value,
  onChange,
}: {
  value: Hours;
  onChange: (value: Hours) => void;
}) {
  return (
    <Segments
      label="Zeitfenster"
      options={SPANS}
      value={value}
      onChange={onChange}
    />
  );
}

export function QualityBox() {
  const [hours, setHours] = useState<Hours>("24");
  const polled = useLive<Quality>(hubPath("quality", { hours }), 120_000);
  return (
    <Section
      id="qualitaet"
      title="Datenqualität und Beobachtungslücken"
      aside={<HoursChoice value={hours} onChange={setHours} />}
    >
      <Shown
        polled={polled}
        what="Datenqualität"
        fits={(x) => String(x.hours) === hours}
      >
        {(data) => <Findings data={data} />}
      </Shown>
    </Section>
  );
}

const MERITS = ["PASSED", "MERITS_ONLY", "MERITS_AND_DATA", "DATA_ONLY"];

function Findings({ data }: { data: Quality }) {
  return (
    <>
      <p className="sr-muted">
        Zeitraum {dayTime(data.from)} bis {dayTime(data.until)} Uhr.
      </p>
      <Source part={data.signals} what="Signalauswertung">
        {(signals) => (
          <Failures data={signals.failures} cut={signals.truncated} />
        )}
      </Source>
      <h3>Abdeckung</h3>
      <Source part={data.capture} what="Erfassung">
        {(capture) => <Metrics items={capture.metrics} />}
      </Source>
      <Source part={data.signals} what="Signale">
        {(signals) => <Metrics items={signals.metrics} />}
      </Source>
      <div className="hb-row">
        <Source part={data.capture} what="Unterbrechungen">
          {(capture) => <Breaks data={capture} />}
        </Source>
        <Source part={data.ages} what="Datenalter">
          {(ages) => (
            <div>
              <h3>Alter der Daten je Quelle</h3>
              <dl className="hb-list">
                {ages.items.map((item) => (
                  <div key={item.key}>
                    <dt>{item.name}</dt>
                    <dd title={item.at ? dayTime(item.at) : undefined}>
                      {item.at === null
                        ? "keine Daten"
                        : `vor ${span(item.age_seconds)}`}
                    </dd>
                  </div>
                ))}
              </dl>
            </div>
          )}
        </Source>
      </div>
    </>
  );
}

type SignalPart = Extract<Quality["signals"], { available: true }>;

function Failures({
  data,
  cut,
}: {
  data: SignalPart["failures"];
  cut: boolean;
}) {
  if (data.signals === 0)
    return (
      <div className="sr-empty">In diesem Zeitraum entstand kein Signal.</div>
    );
  const best = data.improvements[0];
  return (
    <>
      <h3>Woran {num(data.signals)} Signale scheiterten</h3>
      <div
        className="hb-split"
        role="img"
        aria-label={MERITS.map(
          (key) => `${FAILURE[key]}: ${num(data.groups[key] ?? 0)}`,
        ).join(", ")}
      >
        {MERITS.map((key) =>
          data.groups[key] ? (
            <i
              key={key}
              data-group={key}
              style={{ flexGrow: data.groups[key] }}
            />
          ) : null,
        )}
      </div>
      <dl className="hb-facts">
        {MERITS.map((key) => (
          <div key={key} data-group={key}>
            <dt>
              <i aria-hidden="true" /> {FAILURE[key]}
            </dt>
            <dd>
              {num(data.groups[key] ?? 0)}{" "}
              <small>{share((data.groups[key] ?? 0) / data.signals, 0)}</small>
            </dd>
          </div>
        ))}
      </dl>
      {best ? (
        <p>
          <b>Größter Hebel: {best.name}.</b> {best.how} {num(best.affected)}{" "}
          Signalen fehlt dieser Nachweis, bei {num(best.alone)} fehlte nur er.{" "}
          Bestanden hätten sie damit noch nicht: das Ergebnis der Prüfung bleibt
          offen.
        </p>
      ) : null}
      {cut ? (
        <p className="sr-muted">
          Ausgewertet sind nur die neuesten {num(data.signals)} Signale dieses
          Zeitraums.
        </p>
      ) : null}
      <details className="hb-table">
        <summary>Verbesserungen und Prüfungen im Einzelnen</summary>
        <div className="ck-table-wrap ck-stacked">
          <table>
            <thead>
              <tr>
                <th scope="col">Fehlender Nachweis</th>
                <th scope="col">Weg mit vorhandenen Mitteln</th>
                <th scope="col">Preis</th>
                <th scope="col" className="ck-num">
                  Betroffen
                </th>
                <th scope="col" className="ck-num">
                  Fehlt allein
                </th>
              </tr>
            </thead>
            <tbody>
              {data.improvements.map((item) => (
                <tr key={item.key}>
                  <td data-label="Fehlender Nachweis">
                    <b>{item.name}</b>
                  </td>
                  <td data-label="Weg">{item.how}</td>
                  <td data-label="Preis">{item.cost}</td>
                  <td data-label="Betroffen" className="ck-num">
                    {num(item.affected)}
                  </td>
                  <td data-label="Fehlt allein" className="ck-num">
                    {num(item.alone)}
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
                <th scope="col">Pflichtprüfung</th>
                <th scope="col" className="ck-num">
                  Bestanden
                </th>
                <th scope="col" className="ck-num">
                  Nicht bestanden
                </th>
                <th scope="col" className="ck-num">
                  Offen, Daten fehlen
                </th>
              </tr>
            </thead>
            <tbody>
              {data.checks.map((item) => (
                <tr key={item.key}>
                  <td data-label="Pflichtprüfung">
                    <Link href={signalsHref({ reason: item.key })}>
                      {item.name}
                    </Link>
                  </td>
                  <td data-label="Bestanden" className="ck-num">
                    {num(item.passed)}
                  </td>
                  <td data-label="Nicht bestanden" className="ck-num">
                    {num(item.refused)}
                  </td>
                  <td data-label="Offen" className="ck-num">
                    {num(item.open)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </>
  );
}

function Metrics({ items }: { items: Metric[] }) {
  return (
    <ul className="hb-metrics">
      {items.map((item) => (
        <li key={item.key}>
          <details>
            <summary>
              <span>{item.name}</span>
              <Meter value={item.share} />
              <b>
                {item.state === "UNKNOWN" || item.share === null
                  ? "unbekannt"
                  : share(item.share, item.share < 0.1 ? 1 : 0)}
              </b>
              <small>
                {item.numerator === null || item.denominator === null
                  ? (item.reason ?? "nicht belegt")
                  : `${num(item.numerator)} von ${num(item.denominator)} ${item.unit}`}
              </small>
            </summary>
            <p>
              <b>Gezählt:</b> {item.basis}
            </p>
            <p>
              <b>Grenze:</b> {item.limits}
            </p>
          </details>
        </li>
      ))}
    </ul>
  );
}

function Breaks({
  data,
}: {
  data: Extract<Quality["capture"], { available: true }>;
}) {
  const { interruptions: x, stream } = data;
  const recent = [...x.list].reverse();
  return (
    <div>
      <h3>Unterbrechungen</h3>
      <dl className="hb-list">
        <div>
          <dt>Budgetpausen</dt>
          <dd>
            {num(x.budget_pauses)}, zusammen {span(x.budget_seconds)}
          </dd>
        </div>
        <div>
          <dt>Ohne beobachteten Markt</dt>
          <dd>{span(x.other_seconds)}</dd>
        </div>
        <div>
          <dt>Aufzeichnung ausgefallen</dt>
          <dd>{span(x.missing_seconds)}</dd>
        </div>
        <div>
          <dt>Datenstrom unterbrochen</dt>
          <dd>{span(stream.outage_seconds)}</dd>
        </div>
        <div>
          <dt>Neuverbindungen</dt>
          <dd>{num(stream.reconnects)}</dd>
        </div>
      </dl>
      <details className="hb-table">
        <summary>Einzelne Lücken und Enden der Beobachtung</summary>
        <ul>
          {recent.map((gap) => (
            <li key={gap.from}>
              {dayTime(gap.from)} bis{" "}
              {gap.open ? "jetzt" : clockTime(gap.until)} ({span(gap.seconds)}):{" "}
              {CAUSE[gap.cause] ?? gap.cause}
            </li>
          ))}
        </ul>
        <p>
          {Object.entries(stream.ends)
            .map(([key, n]) => `${WATCH_END[key] ?? key}: ${num(n)}`)
            .join(" · ")}
        </p>
        <p className="sr-muted">
          {x.basis} Datenstrom: {stream.basis}.
        </p>
      </details>
    </div>
  );
}
