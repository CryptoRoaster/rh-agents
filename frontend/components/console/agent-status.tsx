"use client";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { ArrowUpRight, Info } from "lucide-react";
import {
  ENGINE_LABEL,
  MODEL_LABEL,
  SCOPE_LABEL,
  VALIDATION_LABEL,
  runChoiceLabel,
  topEntries,
  type AgentEntry,
  type AgentsResponse,
  type ModelValidation,
  type PilotReport,
  type RoleAnalysis,
  type RunDetail,
} from "@/lib/agents-api";
import { consoleAgents } from "@/lib/console-data";
import { ModelValidationSection, RoleQuality } from "./agent-model";
import { PilotSection } from "./pilot-section";
import { AgentNetwork } from "./agent-network";
import { OfflineSection } from "./agent-offline";
import { Sidebar } from "./sidebar";
import { AgentBadge, StatusBadge } from "./ui";
import { AGENT_RUN_PARAM, useAgents } from "./use-agents";

const RELATION_LABEL = {
  OFFLINE_CAPABILITY: "Offline-Fähigkeit",
  FUTURE_SCOPE: "Künftige Zuständigkeit",
  BUDGET_SHARE: "Budgetanteil",
  BOUNDARY: "Grenze",
} as const;

// The ten roles as the backend registry describes them, with the offline
// evidence of the reference replay run. Nothing here is live telemetry.
export function AgentStatusPage() {
  const params = useSearchParams();
  const loaded = useAgents(params?.get(AGENT_RUN_PARAM) ?? null);
  return (
    <div className="workspace">
      <a className="skip-link" href="#agents-main">
        Zum Inhalt springen
      </a>
      <Sidebar current="agents" />
      <div className="main-wrap">
        <header className="page-top">
          <div>
            <p className="page-eyebrow">
              <Link href="/">rh/agents</Link> <span aria-hidden="true">/</span>{" "}
              Agents
            </p>
            <h1>Agenten und Entwicklungsstand</h1>
          </div>
          <p className="page-top-note">
            <Info size={15} aria-hidden="true" />
            Quelle: Backend-Registry (/api/agents) und verifizierte
            Offline-Läufe
          </p>
        </header>
        <main id="agents-main" className="agents-page" lang="de">
          <div className="evidence-banner" role="note">
            <strong>Offline-Befunde, keine Live-Aktivität.</strong>
            <span>
              Kein Agent läuft autonom: Alle Worker-Schalter stehen
              standardmäßig auf aus, der Handelsmodus ist OBSERVE. Zahlen
              stammen ausschließlich aus Offline-Replays aufgezeichneter
              Beobachtungen.
            </span>
          </div>
          {loaded.state === "loading" ? (
            <p role="status">Lade Agenten-Registry …</p>
          ) : loaded.state === "error" ? (
            <p role="status" data-tone="error">
              Agenten-Registry nicht erreichbar ({loaded.message}). Es werden
              keine Ersatzwerte gezeigt.
            </p>
          ) : (
            <Loaded
              agents={loaded.registry.agents}
              run={loaded.run}
              model={loaded.model}
              pilot={loaded.pilot}
              auxiliary={loaded.registry.auxiliary}
              evidence={loaded.registry.offline_evidence}
            />
          )}
        </main>
      </div>
    </div>
  );
}

function Loaded({
  agents,
  run,
  model,
  pilot,
  auxiliary,
  evidence,
}: {
  agents: AgentEntry[];
  run: RunDetail | null;
  model: ModelValidation | null;
  pilot: PilotReport | null;
  auxiliary: Record<string, string>;
  evidence: AgentsResponse["offline_evidence"];
}) {
  const implemented = agents.filter(
    (item) => item.state.implementation.state === "IMPLEMENTED",
  ).length;
  const validated = agents.filter(
    (item) =>
      item.state.offline_validation.state === "OFFLINE_VALIDATED_REAL_DATA",
  ).length;
  return (
    <>
      <section className="panel agents-summary" aria-label="Zusammenfassung">
        <dl>
          <div>
            <dt>Implementiert</dt>
            <dd>{implemented}</dd>
          </div>
          <div>
            <dt>Offline auf echten Daten geprüft</dt>
            <dd>{validated}</dd>
          </div>
          <div>
            <dt>Standardmäßig aus</dt>
            <dd>
              {
                agents.filter(
                  (item) =>
                    item.state.activation.state === "DISABLED_BY_DEFAULT",
                ).length
              }
            </dd>
          </div>
          <div>
            <dt>Autonom aktiv</dt>
            <dd>0</dd>
          </div>
        </dl>
        <p>
          {Object.entries(auxiliary)
            .map(([name, text]) => `${name}: ${text}.`)
            .join(" ")}
        </p>
      </section>
      <div className="agents-network-wrap">
        <AgentNetwork />
      </div>
      <PilotSection pilot={pilot} />
      <ReferencePicker evidence={evidence} />
      <OfflineSection run={run} />
      <ModelValidationSection model={model} />
      <nav className="agents-index" aria-label="Agenten">
        {agents.map((item) => (
          <a key={item.name} href={`#${item.name.toLowerCase()}`}>
            {item.name}
          </a>
        ))}
      </nav>
      {agents.map((item) => (
        <AgentSection
          key={item.name}
          entry={item}
          model={model}
          analysis={run?.summary?.analysis?.roles?.[item.name]}
        />
      ))}
    </>
  );
}

function AgentSection({
  entry,
  model,
  analysis,
}: {
  entry: AgentEntry;
  model: ModelValidation | null;
  analysis: RoleAnalysis | undefined;
}) {
  const agent = consoleAgents.find((item) => item.name === entry.name)!;
  const id = entry.name.toLowerCase();
  const validation = entry.state.offline_validation;
  const verdicts = (validation.evidence?.verdicts ??
    validation.evidence?.decisions ??
    validation.evidence?.reasons) as Record<string, number> | undefined;
  const gaps = validation.evidence?.gaps as Record<string, number> | undefined;
  return (
    <section
      className="panel agent-status"
      id={id}
      aria-labelledby={`${id}-title`}
    >
      <header className="agent-status-head">
        <AgentBadge agent={agent} />
        <div>
          <h2 id={`${id}-title`}>{entry.name}</h2>
          <p>{entry.role}</p>
        </div>
        <div className="agent-status-tags">
          <StatusBadge
            tone={
              validation.state === "OFFLINE_VALIDATED_REAL_DATA"
                ? "green"
                : "slate"
            }
          >
            {VALIDATION_LABEL[validation.state]}
          </StatusBadge>
          <StatusBadge tone="slate">
            Standardmäßig aus · keine Laufzeit-Evidenz
          </StatusBadge>
          <span className="agent-engine">{ENGINE_LABEL[entry.engine]}</span>
        </div>
      </header>
      <p className="agent-status-summary">{entry.summary}</p>
      <div className="agent-status-grid">
        <div>
          <h3>Fähigkeiten</h3>
          <ul>
            {entry.capabilities.map((item) => (
              <li key={item.id}>
                {item.title}
                <span className="agent-cap-tags">
                  {SCOPE_LABEL[item.scope]} · {MODEL_LABEL[item.model]}
                  {entry.state.implementation.capabilities[item.id]
                    ? ""
                    : " · fehlt"}
                </span>
                <code className="agent-path">{item.module}</code>
              </li>
            ))}
          </ul>
        </div>
        <div>
          <h3>Evidenz und Abhängigkeiten</h3>
          <ul>
            {entry.workflow ? (
              <li>
                Liefert <code>{entry.workflow.evidence_type}</code> ·{" "}
                {entry.workflow.required ? "Pflicht" : "optional"} ·{" "}
                {entry.workflow.safety_critical
                  ? "sicherheitskritisch"
                  : "nicht sicherheitskritisch"}
              </li>
            ) : null}
            {entry.needs.map((item) => (
              <li key={item}>braucht: {item}</li>
            ))}
            {entry.produces.map((item) => (
              <li key={item}>erzeugt: {item}</li>
            ))}
          </ul>
          <h3>Schnittstellen</h3>
          <ul>
            <li>von: {entry.depends_on.join(", ") || "—"}</li>
            <li>an: {entry.feeds.join(", ") || "—"}</li>
          </ul>
        </div>
        <div>
          <h3>Betrieb</h3>
          <ul>
            {entry.operation.flags.map((item) => (
              <li key={item}>
                {item.includes("=") ? (
                  <code className="agent-flag">{item}</code>
                ) : (
                  item
                )}
              </li>
            ))}
            <li>{entry.operation.requires}</li>
            <li>{entry.operation.real_data}</li>
            {entry.interface_test_doubles.map((item) => (
              <li key={item}>
                Schnittstellentest mit Testdouble: {item} (kein Nachweis von
                Modellurteil)
              </li>
            ))}
          </ul>
        </div>
        <div>
          <h3>Fehlt noch</h3>
          <ul>
            {entry.gaps.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      </div>
      <div className="agent-offline">
        <h3>Offline-Evidenz</h3>
        {validation.state === "OFFLINE_VALIDATED_REAL_DATA" ? (
          <p>
            {validation.decisions} Entscheidungen im Lauf{" "}
            <code>{validation.run_id}</code> ({validation.knowledge_mode}).
            Befunde:{" "}
            {topEntries(verdicts, 4)
              .map(([code, count]) => `${code} ${count}`)
              .join(" · ") || "—"}
            {gaps && Object.keys(gaps).length
              ? `. Häufigste Lücken: ${topEntries(gaps, 3)
                  .map(([code, count]) => `${code} ${count}`)
                  .join(" · ")}`
              : ""}
          </p>
        ) : (
          <p>{validation.basis}</p>
        )}
      </div>
      <RoleQuality role={entry.name} model={model} analysis={analysis} />
      <div className="agent-solana">
        <h3>Bezug zu Solana Intelligence</h3>
        {entry.solana.length === 0 ? (
          <p>Kein eigener Solana-Bezug über den Offline-Prozess hinaus.</p>
        ) : (
          <ul>
            {entry.solana.map((relation) => (
              <li key={relation.text}>
                <span className="relation-kind">
                  {RELATION_LABEL[relation.kind]}
                </span>
                {relation.text} <small>Quelle: {relation.source}</small>
                {relation.href ? (
                  <Link href={relation.href}>
                    {relation.link_label}
                    <ArrowUpRight size={13} aria-hidden="true" />
                  </Link>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

const SELECTED_BY = {
  REQUESTED: "hier ausgewählt",
  CONFIGURED: "vom Betrieb festgelegt",
  RULE: "nach Regel: neueste Daten zuerst, dann neuester Replay",
  NONE: "kein Lauf",
} as const;

// Which verified offline run the page shows. The choice lives in the URL
// (`?run=`), so a historical run stays reachable and shareable; without it
// the backend's rule decides, and a later replay of older data never pushes
// a run on newer data out of the reference.
function ReferencePicker({
  evidence,
}: {
  evidence: AgentsResponse["offline_evidence"];
}) {
  const router = useRouter();
  const runs = evidence.runs ?? [];
  if (!runs.length) return null;
  const current = runs.find((item) => item.run_id === evidence.reference_run);
  return (
    <section
      className="panel reference-picker"
      aria-labelledby="reference-title"
    >
      <h2 id="reference-title">Referenzlauf</h2>
      <label className="reference-field">
        Offline-Lauf
        <select
          value={evidence.reference_run ?? ""}
          onChange={(event) =>
            router.replace(
              event.target.value
                ? `/agents?${AGENT_RUN_PARAM}=${event.target.value}`
                : "/agents",
            )
          }
        >
          {runs.map((item) => (
            <option key={item.run_id} value={item.run_id}>
              {runChoiceLabel(item)}
            </option>
          ))}
        </select>
      </label>
      <p className="reference-note">
        Gewählt: {SELECTED_BY[evidence.reference_selected_by ?? "NONE"]}.
        {current && !current.eligible_as_reference
          ? " Dieser Lauf ist keine Validierungsbasis (Rekonstruktion oder Kill-Switch); er ist zum Nachlesen ausgewählt."
          : ""}{" "}
        <button type="button" onClick={() => router.replace("/agents")}>
          Regel anwenden
        </button>
      </p>
    </section>
  );
}
