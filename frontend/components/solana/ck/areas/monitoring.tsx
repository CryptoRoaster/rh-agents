"use client";
import {
  clock,
  duration,
  label,
  num,
  percent,
  when,
  windowLabel,
  withRun,
  type CollectionPlan,
  type MonitoringReport,
  type PlannerSimulation,
  type Replay,
  type RunCoverage,
} from "@/lib/cockpit";
import { useCockpit, useRead } from "../shell";
import {
  Details,
  Empty,
  Facts,
  Figure,
  Figures,
  Panel,
  Read,
  SelectionNote,
  Table,
  Tag,
} from "../ui";

const PHASES: [string, string][] = [
  ["started_at", "Fenster beginnt"],
  ["last_helius_request_at", "Letzte Provider-Anfrage"],
  ["last_pumpportal_frame_at", "Letzte Stream-Nachricht"],
  ["window_end_at", "Beobachtungsfenster endet"],
  ["provider_deadline_at", "Provider-Deadline"],
  ["halted_at", "Stopp ausgelöst"],
  ["drain_started_at", "Drain beginnt"],
  ["socket_closed_at", "Stream geschlossen"],
  ["tasks_drained_at", "Aufgaben beendet"],
  ["drain_deadline_at", "Drain-Deadline"],
  ["stopped_at", "Lauf gestoppt"],
];

const CLASSES = [
  "MEASURED_COMPARABLE",
  "MEASURED_NOT_COMPARABLE",
  "MEASURED_NO_DQ_RECORD",
  "PENDING_OVERDUE",
  "DUE_AFTER_RUN",
  "CURVE_CLOSED",
  "NO_REFERENCE",
  "INCOMPLETE_OBSERVATION",
];

function classEvidence(name: string) {
  if (name === "MEASURED_COMPARABLE") return "measured" as const;
  if (name === "DUE_AFTER_RUN") return "pending" as const;
  if (name === "PENDING_OVERDUE" || name === "INCOMPLETE_OBSERVATION")
    return "missing" as const;
  if (name.startsWith("MEASURED_")) return "excluded" as const;
  return "context" as const;
}

// Monitoring: runs, measurement windows, coverage gaps, diagnostics and the
// offline adaptive-monitoring simulation. Nothing here starts a process.
export function MonitoringArea() {
  const { run } = useCockpit();
  const report = useRead<MonitoringReport>(withRun("monitoring", run));
  return (
    <Read polled={report} what="Monitoring">
      {(data) => (
        <>
          <SelectionNote selection={data.selection} />
          <div className="ck-banner" role="note">
            <strong>Kein aktives Monitoring.</strong>
            Das Cockpit startet keinen Beobachtungsprozess und ruft keinen
            Provider auf. Die adaptive Logik unten ist eine Offline-Simulation
            auf aufgezeichneten Daten.
          </div>
          {data.runs.length === 0 ? (
            <Empty>Es wurde noch kein Beobachtungslauf aufgezeichnet.</Empty>
          ) : (
            data.runs.map((item) => (
              <RunReport
                key={item.coverage.run.run_id}
                coverage={item.coverage}
                windows={item.windows}
                replay={item.replay}
              />
            ))
          )}
          <CollectionPlanPanel run={run} />
        </>
      )}
    </Read>
  );
}

const NEEDS: [string, string][] = [
  ["EARLY_OBSERVATION", "Frühe Beobachtung"],
  ["DUE_WINDOW", "Fällige Messfenster"],
  ["HOLDER_CAPTURE", "Halter-Lesungen"],
  ["TRADE_ACTIVITY", "Handelsfluss"],
  ["WALLET_DEEPENING", "Wallet-Vertiefung"],
];

function share(value: number | undefined): string {
  if (value === undefined) return "–";
  return percent(value, 1);
}

// The next collection, prepared and disabled. The figures are a planner
// simulation on recorded detection times; nothing is started or reserved.
function CollectionPlanPanel({ run }: { run: string | null }) {
  const plan = useRead<CollectionPlan>(withRun("collection-plan", run));
  return (
    <Read polled={plan} what="Erhebungsplan">
      {(data) => (
        <Panel title="Nächste Datenerhebung (vorbereitet)" id="collection-plan">
          <div className="ck-banner" data-tone="warn" role="note">
            <strong>Deaktiviert, nicht genehmigt.</strong>
            Plan {data.plan}: keine Genehmigung vorhanden, nichts gestartet,
            nichts reserviert. Die Zahlen unten sind eine Simulation auf
            aufgezeichneten Erkennungszeiten, keine Provider-Abrechnung.
          </div>
          <Facts
            items={[
              [
                "Status",
                <Tag key="s" evidence="excluded">
                  {label(data.status)}
                </Tag>,
              ],
              [
                "Umfang",
                `${num(Number(data.scope.followed_launches))} Launches, ${num(Number(data.scope.observation_minutes))} Minuten`,
              ],
              [
                "Reservierte Credits höchstens",
                `${num(data.limits.helius.max_reserved_credits)} (Tagesgrenze ${num(data.limits.helius.day_cap_reserved_credits)})`,
              ],
              [
                "Grenzen Helius",
                `${num(data.limits.helius.max_rps)} Anfragen/s, ${num(data.limits.helius.max_concurrency)} gleichzeitig, ${num(data.limits.helius.credit_rate_per_300s)} Credits je 5 Minuten`,
              ],
              [
                "Benötigte Migration",
                data.required_migrations
                  .map((item) => `${item.database} v${item.version}`)
                  .join(", ") || "keine",
              ],
            ]}
          />
          {data.simulation.length === 0 ? (
            <Empty>
              Keine Simulation: der gewählte Lauf hat keine aufgezeichneten
              echten Launches.
            </Empty>
          ) : (
            <SimulationTable runs={data.simulation} />
          )}
          <Details summary="Offene Entscheidungen des Operators">
            {data.open_decisions.map((item) => (
              <div key={item.id} className="ck-note">
                <strong>{item.question}</strong>
                <ul>
                  {item.options.map((option) => (
                    <li key={option}>{option}</li>
                  ))}
                </ul>
                Risiko: {item.risk}
              </div>
            ))}
          </Details>
          <Details summary="Kostenmodell, Abbruchbedingungen und Ablauf">
            <Table
              caption="Kostenmodell je Methode"
              head={[
                { text: "Methode" },
                { text: "Reserviert", numeric: true },
                { text: "Erwartet", numeric: true },
                { text: "Grundlage" },
              ]}
            >
              {data.cost_model.map((row) => (
                <tr key={row.method}>
                  <td>{row.method}</td>
                  <td className="ck-num">{num(row.reserved_credits)}</td>
                  <td className="ck-num">{num(row.expected_credits)}</td>
                  <td>{label(row.expected_basis)}</td>
                </tr>
              ))}
            </Table>
            {data.cost_calibration ? (
              <Facts
                items={[
                  ["Kostenmodell", data.cost_model_version ?? "unbekannt"],
                  [
                    "Kalibrierung je Methode",
                    `${label(data.cost_calibration.status)}: ${Object.entries(
                      data.cost_calibration.methods,
                    )
                      .map(([method, state]) => `${method} ${label(state)}`)
                      .join(", ")}`,
                  ],
                  [
                    "Reservierungen geändert",
                    data.cost_calibration.reservations_changed ? "ja" : "nein",
                  ],
                ]}
              />
            ) : null}
            <ul className="ck-note">
              {data.abort_conditions.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
            <Facts
              items={[
                ["Sicherung", data.procedure.backup.join("; ")],
                ["Aktivierung", data.procedure.activation.join("; ")],
                ["Deaktivierung", data.procedure.deactivation.join("; ")],
                ["Offline-Auswertung", data.offline_evaluation.join("; ")],
              ]}
            />
          </Details>
        </Panel>
      )}
    </Read>
  );
}

function SimulationTable({ runs }: { runs: PlannerSimulation[] }) {
  return (
    <Table
      caption="Simulierte Abdeckung und Grenzen je Szenario"
      head={[
        { text: "Szenario" },
        { text: "Launches", numeric: true },
        { text: "Reserviert", numeric: true },
        { text: "Anfragen", numeric: true },
        ...NEEDS.map(([, text]) => ({ text, numeric: true })),
        { text: "Stopp" },
      ]}
    >
      {runs.map((item) => (
        <tr key={item.label}>
          <td>
            {item.label.replace(/^SIMULATED:/, "")}{" "}
            <Tag evidence={item.limits_held ? "derived" : "missing"}>
              {item.limits_held ? "Grenzen gehalten" : "Grenze verletzt"}
            </Tag>
          </td>
          <td className="ck-num">
            {num(item.launches)} von {num(item.launches_recorded)}
          </td>
          <td className="ck-num">{num(item.reserved_credits)}</td>
          <td className="ck-num">{num(item.requests)}</td>
          {NEEDS.map(([need]) => (
            <td key={need} className="ck-num">
              {share(item.coverage[need])}
            </td>
          ))}
          <td>{item.stopped ? label(item.stopped) : "–"}</td>
        </tr>
      ))}
    </Table>
  );
}

function RunReport({
  coverage,
  windows,
  replay,
}: {
  coverage: RunCoverage;
  windows: Record<string, Record<string, number>>;
  replay: Replay;
}) {
  const run = coverage.run;
  const timeline = coverage.timeline;
  const afterWindow = timeline.helius_requests_after_window;
  return (
    <>
      <Panel title={`Lauf ${run.label}`} id={`run-${run.run_id}`}>
        <p className="ck-lede">
          {when(run.started_at)} bis {when(run.stopped_at)},{" "}
          {duration(run.duration_seconds)}. Stoppgrund: „
          {label(coverage.stop_reason)}“.
        </p>
        <Figures>
          <Figure
            value={num(coverage.launches)}
            label="Launches"
            evidence="measured"
          />
          <Figure
            value={num(coverage.curve_reads.total)}
            label="Kurvenlesungen"
            evidence="measured"
            hint={`${num(coverage.curve_reads.launches_without_read)} Launches ohne Lesung`}
          />
          <Figure
            value={num(coverage.holder_reads.launches_read)}
            label="Halter gelesen"
            evidence={
              coverage.holder_reads.launches_read ? "measured" : "missing"
            }
            hint={`${num(coverage.holder_reads.launches_not_read)} ohne Lesung`}
          />
          <Figure
            value={afterWindow === null ? "unbekannt" : num(afterWindow)}
            label="Provider-Anfragen nach Fenster"
            evidence={afterWindow === 0 ? "measured" : "missing"}
            hint="muss 0 sein"
          />
        </Figures>
      </Panel>

      <div className="ck-cols">
        <Panel title="Fenster, Deadline und Drain" id={`phases-${run.run_id}`}>
          {!timeline.recorded ? (
            <Empty>
              Dieser Lauf hat keine Zeitleiste aufgezeichnet (älterer Observer).
            </Empty>
          ) : (
            <>
              <p className="ck-note">
                Drei getrennte Phasen: das genehmigte Beobachtungsfenster, die
                Provider-Deadline (danach beginnt keine Anfrage mehr) und der
                lokale Drain (Aufgaben beenden, letzter Datenbank-Durchlauf,
                ohne Provider).
              </p>
              <Table
                caption="Zeitleiste des Laufs"
                head={[{ text: "Ereignis" }, { text: "Zeit" }]}
              >
                {PHASES.filter(([key]) => key in timeline.phases).map(
                  ([key, text]) => (
                    <tr key={key}>
                      <td>{text}</td>
                      <td>{clock(timeline.phases[key])}</td>
                    </tr>
                  ),
                )}
              </Table>
              <Facts
                items={[
                  ["Genehmigt", duration(timeline.approved_seconds)],
                  [
                    "Drain",
                    `${duration(timeline.local_drain_seconds)} von höchstens ${duration(timeline.local_drain_limit_seconds)}`,
                  ],
                  [
                    "Offene Provider-Anfragen beim Stopp",
                    num(timeline.helius_in_flight),
                  ],
                ]}
              />
            </>
          )}
        </Panel>

        <Panel title="Diagnostik und Datenstrom" id={`diag-${run.run_id}`}>
          <Facts
            items={[
              ["Reconnects", num(coverage.reconnects)],
              [
                "Provider-Fehler",
                Object.entries(coverage.provider_errors)
                  .map(([name, count]) => `${label(name)}: ${num(count)}`)
                  .join(", ") || "keine",
              ],
              [
                "Lücken im Stream",
                coverage.gaps.length ? num(coverage.gaps.length) : "keine",
              ],
              ["Durchläufe", num(coverage.passes)],
              [
                "Finality",
                Object.entries(coverage.finality)
                  .map(([name, count]) => `${label(name)} ${num(count)}`)
                  .join(", "),
              ],
              [
                "Erstellungszeit unbekannt",
                num(coverage.creation_time_unknown),
              ],
            ]}
          />
          <Details summary="Gespeicherte Diagnoseproben">
            {!coverage.diagnostics.recorded ? (
              <Empty>Dieser Lauf hat keine Diagnoseproben gespeichert.</Empty>
            ) : (
              <Table
                caption="Diagnoseproben je Klasse"
                head={[
                  { text: "Klasse" },
                  { text: "Gespeichert", numeric: true },
                  { text: "Verworfen (Grenze)", numeric: true },
                ]}
              >
                {Object.keys({
                  ...coverage.diagnostics.kept_by_class,
                  ...coverage.diagnostics.dropped_by_class,
                }).map((name) => (
                  <tr key={name}>
                    <td>{name}</td>
                    <td className="ck-num">
                      {num(coverage.diagnostics.kept_by_class[name] ?? 0)}
                    </td>
                    <td className="ck-num">
                      {num(coverage.diagnostics.dropped_by_class[name] ?? 0)}
                    </td>
                  </tr>
                ))}
              </Table>
            )}
          </Details>
          {coverage.coverage_note ? (
            <p className="ck-note">
              PumpPortal hat keine Sequenznummern und keine Wiederholung:
              Launches während einer Lücke werden nicht nachgeholt;
              Vollständigkeit wird nicht beansprucht.
            </p>
          ) : null}
        </Panel>
      </div>
      <Panel title="Messfenster und Lücken" id={`windows-${run.run_id}`}>
        <WindowTable windows={windows} />
        <p className="ck-note">
          „Fällig nach Laufende“ ist ohne neuen Lauf nicht messbar und wird
          nicht nachgemessen. „Im Lauf fällig, nicht gemessen“ ist eine
          Abdeckungslücke.
        </p>
      </Panel>
      <ReplayPanel replay={replay} />
    </>
  );
}

function WindowTable({
  windows,
}: {
  windows: Record<string, Record<string, number>>;
}) {
  const keys = Object.keys(windows);
  if (keys.length === 0)
    return <Empty>Keine Messfenster für diesen Lauf.</Empty>;
  const present = CLASSES.filter((name) =>
    keys.some((key) => windows[key][name]),
  );
  return (
    <Table
      caption="Messfenster nach Klasse"
      head={[
        { text: "Fenster" },
        ...present.map((name) => ({ text: label(name), numeric: true })),
      ]}
    >
      {keys.map((key) => (
        <tr key={key}>
          <td>{windowLabel(key)}</td>
          {present.map((name) => (
            <td key={name} className="ck-num">
              {windows[key][name] ? (
                <Tag evidence={classEvidence(name)}>
                  {num(windows[key][name])}
                </Tag>
              ) : (
                "–"
              )}
            </td>
          ))}
        </tr>
      ))}
    </Table>
  );
}

function ReplayPanel({ replay }: { replay: Replay }) {
  if (replay.available === false || !replay.simulated)
    return (
      <Panel title="Adaptive Logik (Offline-Simulation)">
        <Empty>
          Simulation nur für beendete Läufe verfügbar (
          {replay.reason ?? "unbekannt"}).
        </Empty>
      </Panel>
    );
  const simulated = replay.simulated;
  const recorded = replay.recorded;
  const timeline = replay.timeline ?? [];
  const peak = Math.max(1, ...timeline.map((pass) => pass.credits));
  const width = 600;
  const height = 110;
  const step = timeline.length > 1 ? width / (timeline.length - 1) : width;
  const points = timeline
    .map(
      (pass, index) =>
        `${index * step},${height - (pass.credits / peak) * (height - 10)}`,
    )
    .join(" ");
  return (
    <Panel title="Adaptive Logik (Offline-Simulation)">
      <div className="ck-banner" data-tone="warn" role="note">
        <strong>Simulation, keine Messung.</strong>
        Policy {replay.policy_version} auf den aufgezeichneten Launches dieses
        Laufs; kein Provider wurde aufgerufen.
      </div>
      <Table
        caption="Simulation im Vergleich zur Aufzeichnung"
        head={[
          { text: "Größe" },
          { text: "Simuliert", numeric: true },
          { text: "Aufgezeichnet", numeric: true },
        ]}
      >
        <tr>
          <td>Credits (erwartet bzw. reserviert)</td>
          <td className="ck-num">{num(simulated.credits)}</td>
          <td className="ck-num">{num(recorded?.credits_reserved)}</td>
        </tr>
        <tr>
          <td>Fällige Messfenster im Lauf rechtzeitig gelesen</td>
          <td className="ck-num">
            {num(simulated.due_windows_read_on_time)} von{" "}
            {num(simulated.due_windows_in_run)}
          </td>
          <td className="ck-num">
            {num(recorded?.due_windows_measured)} von{" "}
            {num(recorded?.due_windows_in_run)}
          </td>
        </tr>
        <tr>
          <td>Halter-Lesungen</td>
          <td className="ck-num">{num(simulated.holder_reads)}</td>
          <td className="ck-num">{num(recorded?.holder_reads)}</td>
        </tr>
        <tr>
          <td>Kurvenlesungen (Konten)</td>
          <td className="ck-num">{num(simulated.curve_reads)}</td>
          <td className="ck-num">{num(recorded?.curve_reads)}</td>
        </tr>
      </Table>
      <figure style={{ margin: 0 }}>
        <svg
          className="ck-spark"
          viewBox={`0 0 ${width} ${height}`}
          preserveAspectRatio="none"
          role="img"
          aria-label={`Simulierte Credits je Durchlauf, höchstens ${peak}`}
        >
          <polyline
            points={points}
            fill="none"
            stroke="var(--ck-derived)"
            strokeWidth="2"
          />
        </svg>
        <figcaption className="ck-note">
          Simulierte Credits je 30-Sekunden-Durchlauf (Spitze {num(peak)});
          rechnerisch {num(simulated.credits_per_hour)} Credits pro Stunde.
          Gedrosselte Durchläufe:{" "}
          {Object.entries(simulated.degraded_passes)
            .filter(([, count]) => count)
            .map(([name, count]) => `${name} ${num(count)}`)
            .join(", ") || "keine"}
          . Abdeckung fälliger Fenster:{" "}
          {percent(
            simulated.due_windows_read_on_time,
            simulated.due_windows_in_run,
          )}
          .
        </figcaption>
      </figure>
      <Details summary="Policy-Parameter und Entscheidungen">
        <Facts
          items={Object.entries(replay.policy ?? {}).map(([key, value]) => [
            key,
            num(value),
          ])}
        />
        <p className="ck-note">
          Fällige Messfenster werden zuerst gelesen; WARM-, Halter- und
          HOT-Lesungen treten in dieser Reihenfolge zurück, wenn das
          Credit-Fenster voll ist. Kostenbasis: erwartete Credits je Methode;
          das Ledger reserviert getTransaction weiterhin mit 10.
        </p>
        {(replay.decisions ?? []).length === 0 ? null : (
          <Table
            caption="Erste Entscheidungen der Simulation"
            head={[
              { text: "Zeit" },
              { text: "Gelesen (fällig / HOT / WARM)" },
              { text: "Credits", numeric: true },
              { text: "Gedrosselt" },
            ]}
          >
            {(replay.decisions ?? []).map((decision) => (
              <tr key={decision.at}>
                <td>{clock(decision.at)}</td>
                <td>
                  {num(decision.read.due)} / {num(decision.read.hot)} /{" "}
                  {num(decision.read.warm)}
                </td>
                <td className="ck-num">{num(decision.credits)}</td>
                <td>{decision.degraded.join(", ") || "–"}</td>
              </tr>
            ))}
          </Table>
        )}
      </Details>
    </Panel>
  );
}
