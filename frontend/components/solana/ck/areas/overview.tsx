"use client";
import Link from "next/link";
import {
  change,
  duration,
  label,
  num,
  percent,
  signalTitle,
  valueClassEvidence,
  when,
  withRun,
  type Overview,
  plain,
} from "@/lib/cockpit";
import { useCockpit, useRead } from "../shell";
import {
  Breakdown,
  Empty,
  Facts,
  Figure,
  Figures,
  Panel,
  Read,
  SelectionNote,
  Tag,
} from "../ui";

const VALUE_ORDER = [
  "MEASURED",
  "NOT_COMPARABLE",
  "MEASURED_WITHOUT_DQ",
  "PENDING",
  "MISSING",
  "TERMINAL_STATUS",
];

// Übersicht: what was observed, how complete it is and what stands out.
// Provider counters live in "System & Budget", not here.
export function OverviewArea() {
  const { run } = useCockpit();
  const overview = useRead<Overview>(withRun("overview", run));
  const suffix = run ? `?lauf=${run}` : "";
  return (
    <Read polled={overview} what="Übersicht">
      {(data) => {
        const windows = VALUE_ORDER.map((key) => ({
          key,
          value: data.coverage.value_classes[key] ?? 0,
          evidence: valueClassEvidence(key),
        }));
        const allWindows = windows.reduce((sum, item) => sum + item.value, 0);
        const latest = data.observation.latest_run;
        const modes = data.discovery.modes;
        const modeTotal = Object.values(modes).reduce((a, b) => a + b, 0);
        return (
          <>
            <SelectionNote selection={data.selection} />
            <Panel title="Beobachtungsstatus" id="status">
              <p className="ck-lede">
                {latest
                  ? data.observation.running
                    ? `Lauf ${latest.label} läuft seit ${when(latest.started_at)}.`
                    : `Kein Lauf aktiv. Zuletzt beobachtet: ${latest.label}, ${when(latest.started_at)} bis ${when(latest.stopped_at)} (${duration(latest.duration_seconds)}), beendet mit „${label(latest.stop_reason)}“.`
                  : "Es wurde noch kein Beobachtungslauf aufgezeichnet."}{" "}
                Das Cockpit startet keine Prozesse und fragt keinen Provider ab.
              </p>
              <Figures>
                <Figure
                  value={num(data.discovery.launches)}
                  label="Launches im Lauf"
                  evidence="measured"
                  hint="Provider-Meldungen, on-chain gelesen"
                />
                <Figure
                  value={num(data.discovery.phases.CURVE_COMPLETE ?? 0)}
                  label="Kurve vollständig"
                  evidence="measured"
                />
                <Figure
                  value={
                    data.discovery.migrations_matched === null
                      ? "unbekannt"
                      : num(data.discovery.migrations_matched)
                  }
                  label="Migrationen zugeordnet"
                  evidence={
                    data.discovery.migrations_matched === null
                      ? "missing"
                      : "measured"
                  }
                  hint={
                    data.discovery.migrations_unmatched
                      ? `${num(data.discovery.migrations_unmatched)} ohne Launch im Fenster`
                      : undefined
                  }
                />
                <Figure
                  value={num(data.anomalies.launches_review)}
                  label="Launches zur Prüfung"
                  evidence="derived"
                  hint="Auffälligkeiten, kein Betrugsurteil"
                />
              </Figures>
            </Panel>

            <div className="ck-cols">
              <Panel title="Datenabdeckung der Messfenster" id="coverage">
                {allWindows === 0 ? (
                  <Empty>Für diese Auswahl gibt es keine Messfenster.</Empty>
                ) : (
                  <Breakdown
                    parts={windows}
                    caption={`${num(allWindows)} Outcome-Messfenster. Ausstehend heißt fällig nach Laufende: ohne neuen Lauf nicht messbar.`}
                  />
                )}
                <Facts
                  items={data.coverage.dq_records.map((entry) => [
                    `DQ-Einträge ${entry.run ?? "ohne Lauf"}`,
                    <Tag
                      key="tag"
                      evidence={
                        entry.dq_records === "STORED" ? "measured" : "derived"
                      }
                    >
                      {label(entry.dq_records)}
                    </Tag>,
                  ])}
                />
                <Link href={`/solana/monitoring${suffix}`}>
                  Messfenster und Lücken im Monitoring ansehen
                </Link>
              </Panel>

              <Panel title="Launch-Modi und Zeitquellen" id="modes">
                {modeTotal === 0 ? (
                  <Empty>Keine Launch-Modi bewertet.</Empty>
                ) : (
                  <Breakdown
                    parts={["STANDARD", "MAYHEM", "UNKNOWN"].map((key) => ({
                      key,
                      value: modes[key] ?? 0,
                      evidence: key === "UNKNOWN" ? "missing" : "measured",
                    }))}
                    caption={`Modus aus dem Bonding-Curve-Konto. Grundlage: ${label(data.discovery.mode_basis)}. Mayhem ist ein Programmmodus, kein Betrugshinweis.`}
                  />
                )}
                <p>
                  Erstellungszeit unbekannt bei{" "}
                  <strong>{num(data.coverage.creation_time_unknown)}</strong>{" "}
                  von {num(data.discovery.launches)} Launches (
                  {percent(
                    data.coverage.creation_time_unknown,
                    data.discovery.launches,
                  )}
                  ). Angezeigt wird dann nur die erste Beobachtung als
                  Obergrenze, nie als Erstellungszeit.
                </p>
              </Panel>
            </div>

            <Panel
              title="Relevante Auffälligkeiten"
              id="anomalies"
              aside={
                <Link href={`/solana/rug${suffix}`}>Alle Signale ansehen</Link>
              }
            >
              <p className="ck-note">
                Hinweise zur Prüfung, keine Rug-Klassifizierung und keine
                Wahrscheinlichkeit. Bis zu fünf Launches mit Prüfhinweis.
              </p>
              {data.anomalies.top_review.length === 0 ? (
                <Empty>
                  Keine Launches mit Prüfhinweis in dieser Auswahl. Das ist
                  keine Unbedenklichkeitsaussage: fehlende Evidenz bleibt
                  unbekannt.
                </Empty>
              ) : (
                <ul className="ck-signal-list">
                  {data.anomalies.top_review.map((item) => (
                    <li
                      key={item.launch_id}
                      className="ck-signal"
                      data-evidence="missing"
                    >
                      <header>
                        <strong>{plain(item.symbol ?? item.mint, 32)}</strong>
                        <span className="ck-note">
                          erkannt {when(item.discovered_at)}
                        </span>
                      </header>
                      <span>
                        {item.signals
                          .filter((s) => s.level !== "CONTEXT")
                          .map((s) =>
                            s.code === "PRICE_DROP_OBSERVED"
                              ? `${signalTitle(s.code)} (${change(String(s.value))})`
                              : signalTitle(s.code),
                          )
                          .join(", ")}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </Panel>

            <Panel title="Budget dieses Laufs" id="budget-line">
              {data.budget.length === 0 ? (
                <Empty>
                  Für diese Auswahl ist keine Approval-Zeile gespeichert.
                </Empty>
              ) : (
                <Facts
                  items={data.budget.map((line) => [
                    `${line.run}: Credits`,
                    <span key="v">
                      {num(line.credits_reserved)} reserviert von{" "}
                      {num(line.approval_credits_limit)} genehmigt
                      {line.credits_billed === null
                        ? ", Abrechnung nicht vom Provider bestätigt"
                        : `, ${num(line.credits_billed)} laut Provider abgerechnet`}
                    </span>,
                  ])}
                />
              )}
              <Link href={`/solana/system${suffix}`}>
                Approval-Grenzen und Schutzgrenzen im Detail
              </Link>
            </Panel>
          </>
        );
      }}
    </Read>
  );
}
