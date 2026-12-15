import {
  PILOT_STAGE_LABEL,
  PILOT_STATE_LABEL,
  latestVerdicts,
  type PilotReport,
} from "@/lib/agents-api";

const STAGES = [
  "CLAIM_ONLY",
  "PROBE",
  "WATCH",
  "DEEP_FOLLOW",
  "RELEASED",
  "STATE_UNKNOWN",
] as const;

function time(value: string | undefined | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleTimeString("de-DE", {
    timeZone: "Europe/Berlin",
  });
}

function mib(bytes: number): string {
  return `${Math.round(bytes / 1024 ** 2)} MiB`;
}

// The continuous pilot: what the observer read and what the agents decided
// while it ran. Live observation, a synthetic fixture and "no pilot" are kept
// apart; nothing here is a trade release.
export function PilotSection({ pilot }: { pilot: PilotReport | null }) {
  if (pilot === null || pilot.state === "NONE" || !pilot.observer)
    return (
      <section
        className="panel offline-section"
        id="continuous-pilot"
        aria-labelledby="continuous-pilot-title"
        data-pilot-state={pilot?.state ?? "UNREACHABLE"}
      >
        <h2 id="continuous-pilot-title">Kontinuierlicher Pilotbetrieb</h2>
        <p>
          {pilot === null
            ? "Pilotstatus nicht erreichbar. Es werden keine Ersatzwerte gezeigt."
            : pilot.state === "NONE"
              ? "Kein Pilotbetrieb: keine Live-Beobachtung, keine Live-Analyse. Der Runner ist deaktiviert."
              : `Pilotdaten ${PILOT_STATE_LABEL[pilot.state]}: nicht angezeigt.`}
        </p>
      </section>
    );
  const { observer, analysis } = pilot;
  const ladder = observer.ladder;
  const synthetic = pilot.kind === "SYNTHETIC_FIXTURE";
  const verdicts = latestVerdicts(pilot.recent_decisions ?? []);
  return (
    <section
      className="panel offline-section"
      id="continuous-pilot"
      aria-labelledby="continuous-pilot-title"
      data-pilot-state={pilot.state}
      data-pilot-kind={pilot.kind}
    >
      <header className="offline-head">
        <div>
          <h2 id="continuous-pilot-title">Kontinuierlicher Pilotbetrieb</h2>
          <p>
            <strong className="pilot-kind" data-kind={pilot.kind}>
              {pilot.kind === "LIVE_OBSERVATION"
                ? "LIVE-BEOBACHTUNG"
                : synthetic
                  ? "SYNTHETISCH (Fixture, kein Provider)"
                  : "HERKUNFT UNBEKANNT (nicht als live gewertet)"}
            </strong>{" "}
            · {PILOT_STATE_LABEL[pilot.state]}
            {observer.stop_reason ? ` (${observer.stop_reason})` : ""} · Status{" "}
            {time(observer.written_at)} · keine Handelsfreigabe
          </p>
        </div>
      </header>
      <dl className="offline-facts">
        <div>
          <dt>Erkannte Launches</dt>
          <dd>{ladder.launches}</dd>
        </div>
        <div>
          <dt>Aktiv beobachtet</dt>
          <dd>{ladder.observed_active}</dd>
        </div>
        <div>
          <dt>Tiefenverfolgung jetzt</dt>
          <dd>
            {ladder.deep_active} / {observer.ladder_config.max_concurrent_deep}
          </dd>
        </div>
        <div>
          <dt>Helius-Credits (reserviert)</dt>
          <dd>
            {observer.helius.reserved_credits} /{" "}
            {observer.helius.run_credit_cap} (Takt {observer.paced_credits_now})
          </dd>
        </div>
        <div>
          <dt>Helius-Requests</dt>
          <dd>
            {observer.helius.attempts}
            {observer.helius.run_request_cap
              ? ` / ${observer.helius.run_request_cap}`
              : ""}
          </dd>
        </div>
        <div>
          <dt>Depth-Queue</dt>
          <dd>
            {observer.depth
              ? `${observer.depth.queued} / ${observer.depth.max_queue}`
              : "—"}
          </dd>
        </div>
      </dl>
      <h3>Datenverbindung (PumpPortal)</h3>
      <dl className="offline-facts" data-testid="pilot-stream">
        <div>
          <dt>Verbindung</dt>
          <dd>{observer.pumpportal.ws_state}</dd>
        </div>
        <div>
          <dt>Erstes Marktereignis</dt>
          <dd>
            {observer.pumpportal.stream_started_at
              ? time(observer.pumpportal.stream_started_at)
              : "noch keines"}
          </dd>
        </div>
        <div>
          <dt>Startversuche ohne Ereignis</dt>
          <dd>
            {observer.pumpportal.failed_starts ?? "—"}
            {observer.pumpportal.start_attempts
              ? ` / ${observer.pumpportal.start_attempts}`
              : ""}
          </dd>
        </div>
        <div>
          <dt>Nachrichten / Verbindungen</dt>
          <dd>
            {observer.pumpportal.guard
              ? `${observer.pumpportal.guard.ws_messages} / ${observer.pumpportal.guard.ws_connections}`
              : "—"}
          </dd>
        </div>
        <div>
          <dt>Reconnects</dt>
          <dd>{observer.pumpportal.guard?.reconnects ?? "—"}</dd>
        </div>
        <div>
          <dt>Letzte Nachricht</dt>
          <dd>
            {observer.pumpportal.last_frame_at
              ? time(observer.pumpportal.last_frame_at)
              : "—"}
          </dd>
        </div>
      </dl>
      <h3>Beobachtungsstufen</h3>
      <div className="table-scroll">
        <table className="pilot-stages">
          <thead>
            <tr>
              <th scope="col">Stufe</th>
              <th scope="col">jetzt</th>
              <th scope="col">erreicht</th>
            </tr>
          </thead>
          <tbody>
            {STAGES.map((stage) => (
              <tr key={stage} data-stage={stage}>
                <th scope="row">{PILOT_STAGE_LABEL[stage]}</th>
                <td>{ladder.stages[stage] ?? 0}</td>
                <td>{ladder.reached[stage] ?? 0}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="pilot-note">
        „Nur Claim“ heißt nicht beobachtet: nie inaktiv, unauffällig oder
        sicher. Fehlt eine fällige Beobachtung, gilt „Zustand unbekannt“.
      </p>
      <h3>Analyse während des Laufs</h3>
      {analysis ? (
        <dl className="offline-facts">
          <div>
            <dt>Entscheidungen</dt>
            <dd>
              {analysis.decisions} ({analysis.cases} Fälle)
            </dd>
          </div>
          <div>
            <dt>Ausstehend</dt>
            <dd>{analysis.pending_decisions}</dd>
          </div>
          <div>
            <dt>Neu berechnet / übernommen</dt>
            <dd>
              {analysis.specialists_recomputed} / {analysis.specialists_carried}
            </dd>
          </div>
          <div>
            <dt>Latenz p50 / p90</dt>
            <dd>
              {analysis.latency_seconds
                ? `${analysis.latency_seconds.p50} s / ${analysis.latency_seconds.p90} s`
                : "—"}
            </dd>
          </div>
          <div>
            <dt>Analyst CPU / RAM</dt>
            <dd>
              {analysis.process.cpu_seconds} s /{" "}
              {mib(analysis.process.max_rss_bytes)}
            </dd>
          </div>
          <div>
            <dt>An Intake abgewiesen</dt>
            <dd>
              {Object.entries(analysis.refused_at_intake ?? {})
                .map(([reason, count]) => `${count} ${reason}`)
                .join(", ") || "0"}
            </dd>
          </div>
          <div>
            <dt>Reproduktionsabweichungen</dt>
            <dd>{analysis.reproduction_mismatches}</dd>
          </div>
        </dl>
      ) : (
        <p>Keine Analyse dieses Laufs gefunden.</p>
      )}
      {verdicts.length > 0 && (
        <>
          <h3>Letzte belegte Agentenanalyse</h3>
          <div className="table-scroll">
            <table className="pilot-verdicts">
              <thead>
                <tr>
                  <th scope="col">Agent</th>
                  <th scope="col">Urteil</th>
                  <th scope="col">Zeitpunkt</th>
                </tr>
              </thead>
              <tbody>
                {verdicts.map((item) => (
                  <tr key={item.role}>
                    <th scope="row">{item.role}</th>
                    <td>{item.verdict ?? "—"}</td>
                    <td>{time(item.at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
      <h3>Strategiehypothesen</h3>
      <p>
        {pilot.hypotheses?.registered ?? 0} Hypothesen vor Kenntnis der Outcomes
        versiegelt (unkalibriert, hypothetisch, nicht ausführbar).
        {pilot.hypotheses?.evaluation
          ? Object.keys(pilot.hypotheses.evaluation.evaluated).length > 0
            ? ` Ausgewertet: ${Object.entries(
                pilot.hypotheses.evaluation.evaluated,
              )
                .map(([key, value]) => `${key} ${value}`)
                .join(", ")}.`
            : " Ausgewertet: keine Hypothese (nichts zu bewerten)."
          : " Outcome-Auswertung erst nach Laufende."}
      </p>
      <p className="pilot-note">
        Integrität: Entscheidungskette {pilot.integrity?.decisions_chain},
        Hypothesenkette {pilot.integrity?.hypotheses_chain}.
      </p>
      {pilot.history && pilot.history.length > 1 ? (
        <>
          <h3>Bisherige Pilotläufe</h3>
          <div className="table-scroll">
            <table className="pilot-history" data-testid="pilot-history">
              <thead>
                <tr>
                  <th scope="col">Lauf</th>
                  <th scope="col">Herkunft</th>
                  <th scope="col">Ende</th>
                  <th scope="col">Launches</th>
                  <th scope="col">Nachrichten</th>
                  <th scope="col">Credits</th>
                  <th scope="col">Entscheidungen</th>
                </tr>
              </thead>
              <tbody>
                {pilot.history.map((item) => (
                  <tr key={item.pilot_id} data-pilot={item.pilot_id}>
                    <td>{item.pilot_id}</td>
                    <td>
                      {item.kind === "LIVE_OBSERVATION"
                        ? "live"
                        : item.kind === "SYNTHETIC_FIXTURE"
                          ? "synthetisch"
                          : "unbekannt"}
                    </td>
                    <td>
                      {item.state === "UNREADABLE"
                        ? "unlesbar"
                        : item.final
                          ? (item.stop_reason ?? "beendet")
                          : "läuft / offen"}
                    </td>
                    <td>{item.launches ?? "—"}</td>
                    <td>{item.ws_messages ?? "—"}</td>
                    <td>{item.helius_reserved_credits ?? "—"}</td>
                    <td>{item.decisions ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      ) : null}
    </section>
  );
}
