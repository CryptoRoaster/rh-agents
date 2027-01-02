"use client";
import { useEffect, useRef, useState, type ReactNode } from "react";
import Link from "next/link";
import { num } from "@/lib/cockpit";
import { span } from "@/lib/signals";
import {
  dayTime,
  HREF,
  hubPath,
  type Consumer,
  type Operations,
  type Service,
} from "@/lib/intelligence";
import { useLive } from "../signals/parts";
import { BackupBox } from "./backup";
import { EfficiencyBox } from "./efficiency";
import { ForwardBox } from "./forward";
import { LatencyBox } from "./latency";
import { Meter, Shown, Source, State, toneOf } from "./parts";
import { QualityBox } from "./quality";

// Operation and budget of all modules. Everything here is read: there is no button
// that starts, stops, restores, deletes or raises anything.

export function OperationsArea() {
  const polled = useLive<Operations>(hubPath("operations"), 30_000);
  return (
    <div className="sr hb">
      <header className="sr-head">
        <div>
          <h1>Betrieb &amp; Budget</h1>
          <p>
            Dienste, Credits, Datensicherung, Datenqualität und Prüftermine ·
            nur Anzeige, keine Steuerung
          </p>
        </div>
      </header>
      <Shown polled={polled} what="Betrieb">
        {(data) => (
          <>
            <Section id="dienste" title="Dienste und Quellen">
              <Services data={data.services} />
            </Section>
            <Section id="budget" title="Budget">
              <Source part={data.budget} what="Budget">
                {(budget) => <Budget data={budget} />}
              </Source>
            </Section>
            <Section id="sicherung" title="Datensicherung">
              <BackupBox data={data.backup} />
            </Section>
          </>
        )}
      </Shown>
      <QualityBox />
      <EfficiencyBox />
      <ForwardBox />
      <LatencyBox />
      <p className="sr-muted">
        Einzelne Läufe und die ältere Kostenansicht:{" "}
        <Link href="/solana/monitoring">Monitoring</Link>,{" "}
        <Link href="/solana/system">System &amp; Budget der Läufe</Link>. Zurück
        zur <Link href={HREF.hub}>Leitstelle</Link>.
      </p>
    </div>
  );
}

// A section a link can lead to. What stands above it may still be loading, so the
// browser's own jump would miss; it is repeated once the content is there.
export function Section({
  id,
  title,
  aside,
  children,
}: {
  id: string;
  title: string;
  aside?: ReactNode;
  children: ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => {
    if (window.location.hash !== `#${id}`) return;
    const jump = () => ref.current?.scrollIntoView?.({ block: "start" });
    jump();
    const late = [400, 1_200].map((ms) => setTimeout(jump, ms));
    // Whoever scrolls in the meantime decides.
    const stop = () => late.forEach(clearTimeout);
    window.addEventListener("wheel", stop, { once: true, passive: true });
    window.addEventListener("touchmove", stop, { once: true, passive: true });
    return () => {
      stop();
      window.removeEventListener("wheel", stop);
      window.removeEventListener("touchmove", stop);
    };
  }, [id]);
  return (
    <section
      ref={ref}
      id={id}
      className="sr-box hb-section"
      aria-labelledby={`${id}-titel`}
    >
      <header>
        <h2 id={`${id}-titel`}>{title}</h2>
        {aside}
      </header>
      {children}
    </section>
  );
}

const MODULES = [
  "Markt",
  "Wallet",
  "Strategie",
  "Signale",
  "Datenbank",
  "Budget",
  "System",
];

function Services({ data }: { data: Operations["services"] }) {
  const [module, setModule] = useState("");
  const order = (item: Service) => {
    const at = MODULES.indexOf(item.module);
    return at < 0 ? MODULES.length : at;
  };
  const modules = [
    ...new Set(
      [...data.items]
        .sort((a, b) => order(a) - order(b))
        .map((item) => item.module),
    ),
  ];
  const items = data.items
    .filter((item) => !module || item.module === module)
    .sort((a, b) => order(a) - order(b));
  const { versions } = data;
  return (
    <>
      {Object.entries(data.missing).map(([name, reason]) => (
        <p key={name} className="sr-muted" role="status">
          Ohne Angaben aus: {name} ({reason}).
        </p>
      ))}
      <div className="si-chips" role="group" aria-label="Modul">
        {["", ...modules].map((name) => (
          <button
            key={name}
            type="button"
            aria-pressed={module === name}
            onClick={() => setModule(name)}
          >
            {name || "Alle"}
          </button>
        ))}
      </div>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Dienst</th>
              <th scope="col">Zustand</th>
              <th scope="col">Letzter Erfolg</th>
              <th scope="col">Heartbeat</th>
              <th scope="col" className="ck-num">
                Rückstand
              </th>
              <th scope="col" className="ck-num">
                Laufzeit
              </th>
              <th scope="col">Version</th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <tr key={item.key}>
                <td data-label="Dienst">
                  <b>{item.name}</b>
                  <small>{item.module}</small>
                </td>
                <td data-label="Zustand">
                  <State tone={toneOf(item.state)}>{item.state_name}</State>
                  <small>
                    {item.text}
                    {item.resume_at
                      ? ` · weiter ab ${dayTime(item.resume_at)}`
                      : ""}
                  </small>
                </td>
                <td data-label="Letzter Erfolg">
                  {item.last_success_at ? (
                    <>
                      {dayTime(item.last_success_at)}
                      <small>vor {span(item.age_seconds)}</small>
                    </>
                  ) : (
                    "nicht gemeldet"
                  )}
                </td>
                <td data-label="Heartbeat">
                  {item.heartbeat_at ? dayTime(item.heartbeat_at) : "–"}
                </td>
                <td data-label="Rückstand" className="ck-num">
                  {item.backlog === null ? "–" : num(item.backlog)}
                </td>
                <td data-label="Laufzeit" className="ck-num">
                  {item.run_seconds === null ? "–" : span(item.run_seconds)}
                </td>
                <td data-label="Version" className="sr-mono">
                  {item.version ? item.version.slice(0, 7) : "–"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="sr-muted">
        „Arbeitet“ setzt einen frischen Erfolg voraus, nicht nur einen laufenden
        Prozess. Eine Budgetpause ist geplant und kein Defekt.{" "}
        {versions.differ
          ? `Verschiedene Codestände in Betrieb: ${versions.known.map((x) => x.slice(0, 7)).join(", ")}. `
          : ""}
        {versions.silent.length
          ? `Ohne eigene Versionsangabe: ${versions.silent.join(", ")}.`
          : ""}
      </p>
    </>
  );
}

function Budget({
  data,
}: {
  data: Extract<Operations["budget"], { available: true }>;
}) {
  const { today, limits, month, enrichment, billing } = data;
  return (
    <>
      <dl className="hb-facts">
        <div>
          <dt>Heute reserviert</dt>
          <dd>{num(today.reserved)}</dd>
        </div>
        <div>
          <dt>Heute modelliert</dt>
          <dd>{num(today.modelled)}</dd>
        </div>
        <div>
          <dt>Heute gemessen</dt>
          <dd>
            {today.billed === null ? "kein Anbieterwert" : num(today.billed)}
          </dd>
        </div>
        <div>
          <dt>Noch frei</dt>
          <dd>{num(today.free)}</dd>
        </div>
        <div>
          <dt>Tageslimit</dt>
          <dd>{num(limits.day)}</dd>
        </div>
        <div>
          <dt>Monatslimit</dt>
          <dd>{num(limits.month)}</dd>
        </div>
      </dl>
      <div className="ck-table-wrap ck-stacked">
        <table>
          <thead>
            <tr>
              <th scope="col">Verbraucher</th>
              <th scope="col" className="ck-num">
                Reserviert
              </th>
              <th scope="col" className="ck-num">
                Modelliert
              </th>
              <th scope="col" className="ck-num">
                Gemessen
              </th>
              <th scope="col" className="ck-num">
                Tageslimit
              </th>
              <th scope="col">Auslastung</th>
            </tr>
          </thead>
          <tbody>
            {data.consumers.map((item) => (
              <ConsumerRow key={item.key} item={item} />
            ))}
          </tbody>
        </table>
      </div>
      <p className="sr-muted">
        {data.basis}{" "}
        {data.computed_at
          ? `Stand der Buchungen ${dayTime(data.computed_at)}, stündlich erneuert. `
          : ""}
        Der Tag beginnt um {data.resets_at}. Im Monat hat die
        Wallet-Anreicherung {num(month.reserved_enrichment)} Credits reserviert.
        {enrichment.resume_at
          ? ` Sie läuft voraussichtlich ab ${dayTime(enrichment.resume_at)} weiter.`
          : ""}
        {billing?.running_ends_at
          ? ` Abrechnungszeitraum bis ${dayTime(billing.running_ends_at)}.`
          : ""}
      </p>
    </>
  );
}

function ConsumerRow({ item }: { item: Consumer }) {
  const local = item.key === "local";
  return (
    <tr>
      <td data-label="Verbraucher">
        <b>{item.name}</b>
        {local ? <small>rechnet nur auf diesem Rechner</small> : null}
      </td>
      <td data-label="Reserviert" className="ck-num">
        {num(item.reserved)}
      </td>
      <td data-label="Modelliert" className="ck-num">
        {item.modelled === null ? "–" : num(item.modelled)}
      </td>
      <td data-label="Gemessen" className="ck-num">
        {item.measured === null ? "–" : num(item.measured)}
      </td>
      <td data-label="Tageslimit" className="ck-num">
        {item.limit === null ? "–" : num(item.limit)}
      </td>
      <td data-label="Auslastung">
        {item.limit ? (
          <Meter
            value={item.reserved === null ? null : item.reserved / item.limit}
          />
        ) : (
          "–"
        )}
      </td>
    </tr>
  );
}
