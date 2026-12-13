"use client";
import { useEffect, useState } from "react";
import {
  DISPOSITION_LABEL,
  readAgents,
  topEntries,
  type CaseItem,
  type CasesResponse,
  type Counts,
  type DecisionEntry,
  type QualityFigures,
  type RunDetail,
  type RunSummary,
} from "@/lib/agents-api";

// The offline decision process, as one verified replay run recorded it. Every
// figure is a count from that run; there is no score, return or hit rate.
const STAGES = [
  ["Aufnahme", "COMMANDER-Gates: Chain, Fixture, Alter"],
  ["Spezialisten", "ORBIT · ATLAS · SIGNAL · VECTOR, danach PULSE · ANCHOR"],
  ["Workflow", "TradeCaseEvaluator (trade-case-v2)"],
  ["FUSE", "beratende Synthese, gibt nichts frei"],
  ["COMMANDER", "Koordination unter echten Steuerwerten (OBSERVE)"],
  ["SENTINEL", "Admission für jeden Fall; Kill-Switch zuerst"],
  ["LEDGER", "hashverkettetes Entscheidungsprotokoll"],
] as const;

// One quality group of a row; absent in runs from before evaluation version 2.
function figures(group: QualityFigures | undefined): string {
  if (!group) return "nicht getrennt";
  return `${group.samples} / ${group.median ?? "—"}`;
}

function CountList({
  counts,
  label,
}: {
  counts: Counts | undefined;
  label: string;
}) {
  const items = topEntries(counts, 8);
  return (
    <div className="offline-counts">
      <h3>{label}</h3>
      {items.length === 0 ? (
        <p>Keine Einträge.</p>
      ) : (
        <ul>
          {items.map(([code, count]) => (
            <li key={code}>
              <code>{code}</code>
              <span>{count}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export function OfflineSection({ run }: { run: RunDetail | null }) {
  if (run === null)
    return (
      <section
        className="panel offline-section"
        id="offline"
        aria-labelledby="offline-title"
      >
        <h2 id="offline-title">Offline-Entscheidungsprozess</h2>
        <p>
          Kein verifizierter Offline-Lauf vorhanden. Ohne Lauf wird keine Rolle
          als offline geprüft geführt.
        </p>
      </section>
    );
  const { manifest, integrity, summary, evaluation } = run;
  const offsets = Object.entries(summary?.dispositions_by_offset ?? {});
  const dispositions = Array.from(
    new Set(offsets.flatMap(([, counts]) => Object.keys(counts))),
  ).sort();
  return (
    <section
      className="panel offline-section"
      id="offline"
      aria-labelledby="offline-title"
    >
      <header className="offline-head">
        <div>
          <h2 id="offline-title">Offline-Entscheidungsprozess</h2>
          <p>
            Replay aufgezeichneter Beobachtungen (
            {manifest.bundle.runs.map((item) => item.label).join(", ")}
            ), punktgenau im Modus {manifest.config.knowledge_mode}. Keine
            Live-Aktivität, keine Order, kein Trade.
          </p>
        </div>
        <dl className="offline-facts">
          <div>
            <dt>Lauf</dt>
            <dd>
              <code>{manifest.run_id}</code>
            </dd>
          </div>
          <div>
            <dt>Fälle / Entscheidungen</dt>
            <dd>
              {manifest.counts.cases} / {manifest.counts.decisions}
            </dd>
          </div>
          <div>
            <dt>Protokoll</dt>
            <dd data-verified={integrity.verified}>
              {integrity.verified
                ? "Hash-Kette verifiziert"
                : "nicht verifiziert"}
            </dd>
          </div>
          <div>
            <dt>An Ausführung weitergegeben</dt>
            <dd>{manifest.execution.forwarded}</dd>
          </div>
          <div>
            <dt>Code / Pipeline</dt>
            <dd>
              <code>{manifest.code_version.slice(0, 12)}</code> /{" "}
              {manifest.config.pipeline}
            </dd>
          </div>
          <div>
            <dt>Netzwerk / Modellaufrufe</dt>
            <dd>
              {manifest.network === "LOCKED" ? "gesperrt" : manifest.network} /{" "}
              {manifest.models.external_calls}
            </dd>
          </div>
        </dl>
      </header>
      <ol className="offline-stages" aria-label="Ablauf">
        {STAGES.map(([title, text]) => (
          <li key={title}>
            <strong>{title}</strong>
            <span>{text}</span>
          </li>
        ))}
      </ol>
      <div className="table-scroll">
        <table aria-label="Entscheidungen je Zeitpunkt">
          <thead>
            <tr>
              <th scope="col">Zeitpunkt nach Erkennung</th>
              {dispositions.map((item) => (
                <th scope="col" key={item}>
                  {DISPOSITION_LABEL[item] ?? item}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {offsets.map(([offset, counts]) => (
              <tr key={offset}>
                <th scope="row">+{offset} s</th>
                {dispositions.map((item) => (
                  <td key={item}>{counts[item] ?? 0}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="offline-grid">
        <CountList label="Hauptgründe" counts={summary?.primary_reasons} />
        <CountList label="Workflow-Status" counts={summary?.workflow_status} />
        <CountList label="SENTINEL-Gründe" counts={summary?.sentinel_reasons} />
        <CountList
          label="Aufnahme (Live-Policy)"
          counts={summary?.live_policy_intake}
        />
      </div>
      <EvidenceDepth summary={summary} />
      {evaluation ? (
        <details className="offline-evaluation">
          <summary>
            Spätere Entwicklung (nach Versiegelung, nur beschreibend)
          </summary>
          <p>{evaluation.label}</p>
          <p className="offline-basis">
            {evaluation.evaluation_version && evaluation.evaluation_version >= 2
              ? "Geprüft vergleichbare (COMPARABLE) und nie geprüfte (UNASSESSED) Fenster getrennt; NOT_COMPARABLE ausgeschlossen."
              : "Ältere Auswertung: Stichproben fassen COMPARABLE und UNASSESSED zusammen; NOT_COMPARABLE ausgeschlossen. Keine getrennte Angabe vorhanden."}
          </p>
          <div className="table-scroll">
            <table aria-label="Beschreibende Auswertung">
              <thead>
                <tr>
                  <th scope="col">+s</th>
                  <th scope="col">Entscheidung</th>
                  <th scope="col">Fenster</th>
                  <th scope="col">Fälle</th>
                  <th scope="col">vor Entscheidung fällig</th>
                  <th scope="col">Vergleichbar n / Median</th>
                  <th scope="col">Ungeprüft n / Median</th>
                  <th scope="col">Zusammen n / Median</th>
                  <th scope="col">≤ {evaluation.drop_watch_threshold}</th>
                  <th scope="col">DQ</th>
                </tr>
              </thead>
              <tbody>
                {evaluation.rows.map((row) => (
                  <tr
                    key={`${row.offset_seconds}-${row.disposition}-${row.window_seconds}`}
                  >
                    <td>{row.offset_seconds}</td>
                    <td>
                      {DISPOSITION_LABEL[row.disposition] ?? row.disposition}
                    </td>
                    <td>{row.window_seconds} s</td>
                    <td>{row.decisions}</td>
                    <td>{row.elapsed_before_decision}</td>
                    <td>{figures(row.by_quality?.COMPARABLE)}</td>
                    <td>{figures(row.by_quality?.UNASSESSED)}</td>
                    <td>
                      {row.price_change_samples} /{" "}
                      {row.price_change_median ?? "—"}
                    </td>
                    <td>{row.drops_at_or_below_watch ?? "—"}</td>
                    <td>
                      {Object.entries(row.quality)
                        .map(([key, value]) => `${key} ${value}`)
                        .join(" · ") || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      ) : null}
      <CaseExplorer runId={manifest.run_id} dispositions={dispositions} />
    </section>
  );
}

const DEPTH_LABEL: Record<string, string> = {
  curve_points: "Kurvenlesungen bis zum Zeitpunkt",
  trade_flow: "Handelsfluss",
  curve_net_flow: "Netto-Zufluss aus Reserven",
  holder_reads: "Halter-Lesungen",
  holder_at_detection: "Halter bei Erkennung",
  size_check: "Analytische Größenprüfung",
  creator_history_coverage: "Creator-Historie",
  indirect_funders: "Indirekte Finanzierer",
  flow_coverage: "Trade-Abdeckung",
  market_states: "Kurvenzustände (Preisbasis SOL)",
};

// Which evidence each decision had at its instant (pipeline v2). Counts only:
// presence of evidence, never its direction, and nothing here is a verdict.
function EvidenceDepth({ summary }: { summary: RunSummary | undefined }) {
  if (!summary?.evidence_depth)
    return (
      <p className="offline-basis">
        Evidenztiefe, Konsistenz und analytische Risikoanfrage wurden für diesen
        Lauf nicht erfasst (Lauf vor Pipeline-Version 2).
      </p>
    );
  return (
    <>
      <h3 className="offline-subhead">Evidenztiefe je Entscheidung</h3>
      <p className="offline-basis">
        Je Entscheidung, was zum Entscheidungszeitpunkt bekannt war. Die
        analytische Risikoanfrage ist vollständig beschrieben, aber nie
        ausführbar: kein TradeIntent, keine Order.
      </p>
      <div className="offline-grid">
        {Object.entries(summary.evidence_depth).map(([key, counts]) => (
          <CountList
            key={key}
            label={DEPTH_LABEL[key] ?? key}
            counts={counts}
          />
        ))}
        <CountList
          label="Risikoanfrage: fehlende Felder"
          counts={summary.risk_request_missing}
        />
        <CountList
          label="Risikoanfrage: Vollständigkeit"
          counts={summary.risk_request_completeness}
        />
        <CountList
          label="FUSE: Widersprüche"
          counts={summary.consistency_conflicts}
        />
        <CountList
          label="FUSE: Übereinstimmungen"
          counts={summary.consistency_agreements}
        />
        {summary.conflict_causes ? (
          <CountList
            label="FUSE: Ursache der Widersprüche"
            counts={summary.conflict_causes}
          />
        ) : null}
        {summary.conflict_origins ? (
          <CountList
            label="FUSE: Herkunft der Widersprüche"
            counts={summary.conflict_origins}
          />
        ) : null}
        {summary.curve_model ? (
          <CountList
            label="ANCHOR: Kurvenmodell je Entscheidung"
            counts={summary.curve_model}
          />
        ) : null}
        {summary.curve_variants ? (
          <CountList
            label="Kurvenvariante (STANDARD / MAYHEM_MODE)"
            counts={summary.curve_variants}
          />
        ) : null}
        {summary.flow_readings ? (
          <CountList
            label="ORBIT: Flow-Lesart"
            counts={summary.flow_readings}
          />
        ) : null}
        {summary.orbit_verdict_basis ? (
          <CountList
            label="ORBIT: Urteilsgrundlage"
            counts={summary.orbit_verdict_basis}
          />
        ) : null}
        {summary.pulse_reasons ? (
          <CountList
            label="PULSE: Trigger-Stand (analytisch)"
            counts={summary.pulse_reasons}
          />
        ) : null}
      </div>
      {summary.curve_model ? (
        <p className="offline-basis">
          Modellgrenzen: Auf MAYHEM_MODE-Kurven verschiebt das Programm die
          virtuellen Reserven nach dem Trade; die Ausführung selbst folgt dem
          Konstantprodukt. Round Trip und Preis nach dem Trade sind dort nicht
          modelliert. Modellvalidierung von ORBIT, SIGNAL und VECTOR:
          vorbereitet, nicht ausgeführt (keine externen Modellaufrufe).
        </p>
      ) : null}
    </>
  );
}

function CaseExplorer({
  runId,
  dispositions,
}: {
  runId: string;
  dispositions: string[];
}) {
  const [filter, setFilter] = useState<string>("");
  const [page, setPage] = useState(0);
  const [cases, setCases] = useState<CasesResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<DecisionEntry | null>(null);
  useEffect(() => {
    let active = true;
    const query = new URLSearchParams({
      offset: String(page * 20),
      limit: "20",
    });
    if (filter) query.set("disposition", filter);
    readAgents<CasesResponse>(`offline/runs/${runId}/cases?${query}`)
      .then((data) => active && (setCases(data), setError(null)))
      .catch(
        (reason: unknown) =>
          active &&
          setError(reason instanceof Error ? reason.message : "unavailable"),
      );
    return () => {
      active = false;
    };
  }, [runId, filter, page]);
  const open = (item: CaseItem) =>
    readAgents<DecisionEntry>(
      `offline/runs/${runId}/decisions/${item.sequence}`,
    )
      .then(setSelected)
      .catch((reason: unknown) =>
        setError(reason instanceof Error ? reason.message : "unavailable"),
      );
  return (
    <div className="case-explorer">
      <div className="case-explorer-head">
        <h3>Fall-Explorer</h3>
        <label>
          Entscheidung{" "}
          <select
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
              setPage(0);
              setSelected(null);
            }}
          >
            <option value="">alle</option>
            {dispositions.map((item) => (
              <option key={item} value={item}>
                {DISPOSITION_LABEL[item] ?? item}
              </option>
            ))}
          </select>
        </label>
      </div>
      {error ? (
        <p role="status" data-tone="error">
          Fälle nicht lesbar ({error}).
        </p>
      ) : null}
      {cases ? (
        <>
          <div className="table-scroll">
            <table aria-label="Fälle">
              <thead>
                <tr>
                  <th scope="col">#</th>
                  <th scope="col">Lauf</th>
                  <th scope="col">+s</th>
                  <th scope="col">Entscheidung</th>
                  <th scope="col">Hauptgrund</th>
                  <th scope="col">ATLAS</th>
                  <th scope="col">ORBIT</th>
                  <th scope="col">FUSE</th>
                  <th scope="col">
                    <span className="sr-only">Details</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {cases.cases.map((item) => (
                  <tr key={item.sequence}>
                    <td>{item.sequence}</td>
                    <td>{item.run_label ?? "—"}</td>
                    <td>{item.offset_seconds}</td>
                    <td>
                      {DISPOSITION_LABEL[item.disposition] ?? item.disposition}
                    </td>
                    <td>
                      <code>{item.primary_reason}</code>
                    </td>
                    <td>{item.verdicts.ATLAS ?? "—"}</td>
                    <td>{item.verdicts.ORBIT ?? "—"}</td>
                    <td>{item.verdicts.FUSE ?? "—"}</td>
                    <td>
                      <button type="button" onClick={() => void open(item)}>
                        Protokoll
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="case-pager">
            <button
              type="button"
              disabled={page === 0}
              onClick={() => setPage(page - 1)}
            >
              Zurück
            </button>
            <span>
              {cases.total === 0 ? 0 : cases.offset + 1}–
              {Math.min(cases.offset + cases.cases.length, cases.total)} von{" "}
              {cases.total}
            </span>
            <button
              type="button"
              disabled={cases.offset + cases.cases.length >= cases.total}
              onClick={() => setPage(page + 1)}
            >
              Weiter
            </button>
          </div>
        </>
      ) : error ? null : (
        <p role="status">Lade Fälle …</p>
      )}
      {selected ? (
        <div className="decision-detail" aria-label="Protokolleintrag">
          <h4>
            Eintrag {selected.sequence} ·{" "}
            {DISPOSITION_LABEL[selected.record.disposition] ??
              selected.record.disposition}
          </h4>
          <p>
            Hash <code>{selected.hash.slice(0, 16)}…</code> · Vorgänger{" "}
            <code>{selected.previous.slice(0, 16)}…</code> · Ausführung{" "}
            <code>{selected.record.execution}</code>
          </p>
          <pre>{JSON.stringify(selected.record, null, 2)}</pre>
        </div>
      ) : null}
    </div>
  );
}
