import Link from "next/link";
import { ArrowUpRight, Info } from "lucide-react";
import {
  AGENT_STATUS,
  AGENT_STATUS_BASIS,
  ENGINE_LABEL,
  STAGE_LABEL,
  type AgentStatus,
  type BuildStage,
} from "@/lib/agent-status";
import { consoleAgents } from "@/lib/console-data";
import { AgentNetwork } from "./agent-network";
import { Sidebar } from "./sidebar";
import { AgentBadge, StatusBadge } from "./ui";

const STAGE_TONE: Record<BuildStage, "green" | "blue" | "slate"> = {
  SERVICE: "green",
  BUILT_RUNNER: "blue",
  BUILT_DISABLED: "slate",
};

const RELATION_LABEL = {
  FUTURE_SCOPE: "Künftige Zuständigkeit",
  BUDGET_SHARE: "Budgetanteil",
  BOUNDARY: "Grenze",
} as const;

// The development state of the ten roles, one section per agent. Everything
// shown is the documented build state of the code base, never telemetry.
export function AgentStatusPage() {
  const counts = AGENT_STATUS.reduce<Record<BuildStage, number>>(
    (acc, item) => ({ ...acc, [item.stage]: acc[item.stage] + 1 }),
    { SERVICE: 0, BUILT_RUNNER: 0, BUILT_DISABLED: 0 },
  );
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
            Stand {AGENT_STATUS_BASIS.commit} · Quellen:{" "}
            {AGENT_STATUS_BASIS.sources}
          </p>
        </header>
        <main id="agents-main" className="agents-page" lang="de">
          <div className="evidence-banner" role="note">
            <strong>Entwicklungsstand, keine Live-Aktivität.</strong>
            <span>
              {AGENT_STATUS_BASIS.note} Kein Agent läuft autonom: Alle
              Worker-Schalter stehen standardmäßig auf aus, der Handelsmodus ist
              OBSERVE.
            </span>
          </div>
          <section
            className="panel agents-summary"
            aria-label="Zusammenfassung"
          >
            <dl>
              <div>
                <dt>{STAGE_LABEL.SERVICE}</dt>
                <dd>{counts.SERVICE}</dd>
              </div>
              <div>
                <dt>{STAGE_LABEL.BUILT_RUNNER}</dt>
                <dd>{counts.BUILT_RUNNER}</dd>
              </div>
              <div>
                <dt>{STAGE_LABEL.BUILT_DISABLED}</dt>
                <dd>{counts.BUILT_DISABLED}</dd>
              </div>
              <div>
                <dt>Autonom aktiv</dt>
                <dd>0</dd>
              </div>
            </dl>
            <p>
              Zusätzlich gibt es die Rolle EARLY: ein deterministischer
              Setup-Erzeuger für junge Pools, der im Early-Workflow VECTOR
              ersetzt. Er gehört nicht zu den zehn Rollen.
            </p>
          </section>
          <div className="agents-network-wrap">
            <AgentNetwork />
          </div>
          <nav className="agents-index" aria-label="Agenten">
            {AGENT_STATUS.map((item) => (
              <a key={item.name} href={`#${item.name.toLowerCase()}`}>
                {item.name}
              </a>
            ))}
          </nav>
          {AGENT_STATUS.map((item) => (
            <AgentSection key={item.name} status={item} />
          ))}
        </main>
      </div>
    </div>
  );
}

function AgentSection({ status }: { status: AgentStatus }) {
  const agent = consoleAgents.find((item) => item.name === status.name)!;
  const id = status.name.toLowerCase();
  return (
    <section
      className="panel agent-status"
      id={id}
      aria-labelledby={`${id}-title`}
    >
      <header className="agent-status-head">
        <AgentBadge agent={agent} />
        <div>
          <h2 id={`${id}-title`}>{status.name}</h2>
          <p>{status.role}</p>
        </div>
        <div className="agent-status-tags">
          <StatusBadge tone={STAGE_TONE[status.stage]}>
            {STAGE_LABEL[status.stage]}
          </StatusBadge>
          <span className="agent-engine">{ENGINE_LABEL[status.engine]}</span>
        </div>
      </header>
      <p className="agent-status-summary">{status.summary}</p>
      <div className="agent-status-grid">
        <div>
          <h3>Implementiert</h3>
          <ul>
            {status.built.map((item) => (
              <li key={item.text}>
                {item.text}
                <code className="agent-path">{item.path}</code>
              </li>
            ))}
          </ul>
        </div>
        <div>
          <h3>Evidenz und Daten</h3>
          <ul>
            {status.evidence.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
          <h3>Schnittstellen</h3>
          <ul>
            {status.interfaces.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
        <div>
          <h3>Betrieb</h3>
          <ul>
            {status.operation.flags.map((item) => (
              <li key={item}>
                {item.includes("=") ? (
                  <code className="agent-flag">{item}</code>
                ) : (
                  item
                )}
              </li>
            ))}
            <li>{status.operation.requires}</li>
            <li>{status.operation.realData}</li>
          </ul>
        </div>
        <div>
          <h3>Fehlt noch</h3>
          <ul>
            {status.missing.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      </div>
      <div className="agent-solana">
        <h3>Bezug zu Solana Intelligence</h3>
        {status.solana.length === 0 ? (
          <p>
            Keine dokumentierte Zuordnung. Solana Intelligence ist vom
            Agentensystem getrennt gebaut; nichts wird erzwungen.
          </p>
        ) : (
          <ul>
            {status.solana.map((relation) => (
              <li key={relation.text}>
                <span className="relation-kind">
                  {RELATION_LABEL[relation.kind]}
                </span>
                {relation.text} <small>Quelle: {relation.source}</small>
                {relation.href ? (
                  <Link href={relation.href}>
                    {relation.linkLabel}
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
