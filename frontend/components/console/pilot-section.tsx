import {
  PILOT_STAGE_LABEL,
  PILOT_STATE_LABEL,
  RUN_STATE_LABEL,
  TASK_STATE_LABEL,
  latestVerdicts,
  missingEvidence,
  type PilotReport,
} from "@/lib/agents-api";

const NEEDS: Record<string, string> = {
  EARLY_OBSERVATION: "Frühbeobachtung",
  HOLDER_CAPTURE: "Holder-Erfassung",
  TRADE_ACTIVITY: "Trade-Fenster",
  WALLET_DEEPENING: "Wallet-Vertiefung",
};

/** Sum a v4 trade mix (`<variant>:<kind>`) by kind, over every curve variant. */
function mixByKind(mix: Record<string, number>): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [key, count] of Object.entries(mix)) {
    const kind = key.slice(key.indexOf(":") + 1);
    out[kind] = (out[kind] ?? 0) + count;
  }
  return out;
}

/** `TX_VERSION_1: 7` → `v1: 7`; refused and unsupported versions apart. */
function versionText(decode: Record<string, number>): string {
  const label = (v: string) =>
    v.toLowerCase() === "legacy" ? "legacy" : `v${v}`;
  const read = Object.entries(decode)
    .filter(([key]) => key.startsWith("TX_VERSION_"))
    .map(([key, n]) => `${label(key.slice("TX_VERSION_".length))}: ${n}`);
  const refused = Object.entries(decode)
    .filter(([key]) => key.startsWith("REFUSED_VERSION_"))
    .map(([key, n]) => `${label(key.slice("REFUSED_VERSION_".length))}: ${n}`);
  const unsupported = decode.UNSUPPORTED_VERSION_IN_ANSWER ?? 0;
  return [
    read.join(", ") || "keine gelesen",
    refused.length ? `verweigert: ${refused.join(", ")}` : null,
    unsupported ? `nicht unterstützt in Antwort: ${unsupported}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

const LATENCY_PARTS: Record<string, string> = {
  settle: "Settle (fest)",
  cadence: "Snapshot-Takt",
  pickup: "Übernahme/Polling",
  compute: "Berechnung",
};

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
  const gaps = missingEvidence(pilot.recent_decisions ?? []);
  const report = observer.depth?.report;
  const pacing = observer.pacing;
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
            {observer.stop_reason ? ` (${observer.stop_reason})` : ""}
            {observer.run_state
              ? ` · Lauf ${RUN_STATE_LABEL[observer.run_state] ?? observer.run_state}`
              : ""}{" "}
            · Status {time(observer.written_at)} · keine Handelsfreigabe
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
      {pacing ? (
        <>
          <h3>Budget und Takt</h3>
          <dl className="offline-facts" data-testid="pilot-pacing">
            <div>
              <dt>Tagesplan</dt>
              <dd>
                {pacing.pace_credits_per_day
                  ? `${pacing.pace_credits_per_day} Credits/24 h (${Math.round(pacing.rate_credits_per_hour)}/h)`
                  : `${Math.round(pacing.rate_credits_per_hour)} Credits/h`}
              </dd>
            </div>
            <div>
              <dt>Freigegeben / verbraucht</dt>
              <dd>
                {pacing.paced_now} / {pacing.spent} von {pacing.cap_credits}
              </dd>
            </div>
            <div>
              <dt>Reserviert für spätere Fenster</dt>
              <dd>
                {pacing.reserved} ({pacing.reservations} Fenster)
              </dd>
            </div>
            <div>
              <dt>Spielraum jetzt</dt>
              <dd>{pacing.headroom}</dd>
            </div>
            <div>
              <dt>Zurückgestellt</dt>
              <dd>
                {Object.entries(pacing.refusals)
                  .map(([reason, count]) => `${count} ${reason}`)
                  .join(", ") || "0"}
              </dd>
            </div>
          </dl>
        </>
      ) : null}
      <h3>Handelsfluss</h3>
      {report ? (
        <>
          <dl className="offline-facts" data-testid="pilot-trades">
            <div>
              <dt>Dekodierte Trades</dt>
              <dd>{report.trades_stored}</dd>
            </div>
            <div>
              <dt>Verfolgte Launches</dt>
              <dd>{report.followed}</dd>
            </div>
            <div>
              <dt>Trade-Fenster</dt>
              <dd>
                {Object.entries(report.windows)
                  .map(([kind, count]) => `${count} ${kind}`)
                  .join(", ") || "keine"}
              </dd>
            </div>
          </dl>
          {report.trade_mix ? (
            <TradeMix mix={report.trade_mix} decode={report.trade_decode} />
          ) : null}
          <dl className="offline-facts pilot-tasks" data-testid="pilot-tasks">
            {Object.entries(report.tasks).map(([need, states]) => (
              <div key={need} data-need={need}>
                <dt>{NEEDS[need] ?? need}</dt>
                <dd className="pilot-task-states">
                  {Object.entries(states)
                    .map(
                      ([state, count]) =>
                        `${count} ${TASK_STATE_LABEL[state] ?? state}`,
                    )
                    .join(", ")}
                </dd>
              </div>
            ))}
          </dl>
          <p className="pilot-note">
            Ein Fenster ohne gelesene Trades heißt „unbekannt“, nie „null
            Trades“. Gesampelte Fenster sind Untergrenzen.
          </p>
        </>
      ) : (
        <p>Keine Trade-Erfassung in diesem Lauf berichtet.</p>
      )}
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
          {analysis.latency_components_seconds
            ? Object.entries(analysis.latency_components_seconds).map(
                ([part, spread]) => (
                  <div key={part} data-latency-part={part}>
                    <dt>Latenz {LATENCY_PARTS[part] ?? part} p50</dt>
                    <dd>{spread.p50} s</dd>
                  </div>
                ),
              )
            : null}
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
      {gaps.length > 0 && (
        <>
          <h3>Fehlende Evidenz (letzte Entscheidungen)</h3>
          <ul className="pilot-gaps" data-testid="pilot-gaps">
            {gaps.map((item) => (
              <li key={item.gap}>
                <code>{item.gap}</code> · {item.count}
              </li>
            ))}
          </ul>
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
                  <th scope="col">Trades</th>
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
                    <td>{item.trades ?? "—"}</td>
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

function TradeMix({
  mix,
  decode,
}: {
  mix: Record<string, number>;
  decode: Record<string, number>;
}) {
  const kind = mixByKind(mix);
  const n = (key: string) => kind[key] ?? 0;
  return (
    <dl className="offline-facts" data-testid="pilot-trade-mix">
      <div>
        <dt>Creator-Erstkauf</dt>
        <dd>{n("CREATOR_FIRST_BUY") + n("CREATOR_FIRST_SELL")}</dd>
      </div>
      <div>
        <dt>Spätere Creator-Trades</dt>
        <dd>
          {n("CREATOR_BUY") + n("CREATOR_SELL")} ({n("CREATOR_BUY")} Käufe,{" "}
          {n("CREATOR_SELL")} Verkäufe)
        </dd>
      </div>
      <div>
        <dt>Markt-Käufe / -Verkäufe</dt>
        <dd>
          {n("MARKET_BUY")} / {n("MARKET_SELL")}
        </dd>
      </div>
      <div>
        <dt>Transaktionsversionen</dt>
        <dd>{versionText(decode)}</dd>
      </div>
    </dl>
  );
}
