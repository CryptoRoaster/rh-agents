"use client";
import Link from "next/link";
import { SortableGroup } from "./sortable";
import { ArrowUpRight } from "lucide-react";
import { consoleAgents, type ConsoleAgent } from "@/lib/console-data";
import { STAGE_LABEL, agentStatus } from "@/lib/agent-status";
import { AgentBadge, DemoLabel, PanelHeading } from "./ui";
export function AgentCard({ agent }: { agent: ConsoleAgent }) {
  const service = agent.kind === "service";
  const status = agentStatus(agent.name);
  return (
    <article className="agent-card">
      <div className="agent-title">
        <AgentBadge agent={agent} />
        <div>
          <h3>{agent.name}</h3>
          <p title={agent.role}>{agent.role}</p>
        </div>
      </div>
      <div className="agent-state" title="Entwicklungsstand aus Code und Doku">
        <i
          className={`dot ${status.stage === "SERVICE" ? "green" : status.stage === "BUILT_RUNNER" ? "blue" : "slate"}`}
        />
        {STAGE_LABEL[status.stage]}
      </div>
      <div className="agent-meter">
        <div className={`meter tone-${agent.tone}`}>
          <i style={{ width: `${agent.metric}%` }} />
        </div>
        <span>{agent.metric}%</span>
      </div>
      <div className="metric-caption">
        {service ? "Demo-Gesundheit" : "Demo-Konfidenz"}
      </div>
      <dl className="agent-metrics">
        <div>
          <dt>{service ? "Demo-Prüfungen" : "Demo verarbeitet"}</dt>
          <dd>{agent.processed}</dd>
        </div>
        <div>
          <dt>
            Angenommen <b>{agent.accepted}</b>
          </dt>
          <dd>
            Abgelehnt <b>{agent.rejected}</b>
          </dd>
        </div>
        {service && (
          <div>
            <dt>Demo-Latenz</dt>
            <dd>{agent.name === "SENTINEL" ? "4" : "2"} ms</dd>
          </div>
        )}
      </dl>
      <div className="last-action">
        <span>
          Letzte Demo-Aktion <time>vor {agent.age}</time>
        </span>
        <strong title={agent.action}>{agent.action}</strong>
      </div>
      <Link
        className="agent-status-link"
        href={`/agents#${agent.name.toLowerCase()}`}
      >
        Entwicklungsstand <ArrowUpRight size={12} aria-hidden="true" />
      </Link>
    </article>
  );
}
export function AgentOverview() {
  return (
    <section className="panel agent-overview" id="agents" data-source="demo">
      <PanelHeading title="Agent Overview">
        <span className="agent-overview-subtitle">
          10 Spezialisten- und Dienstrollen
        </span>
        <DemoLabel />
        <span className="agents-notice">
          Kennzahlen illustrativ · Status aus Code · kein Agent läuft
        </span>
      </PanelHeading>
      <SortableGroup
        group="agents"
        className="agent-grid"
        label="Agentenkarten umsortieren"
        items={consoleAgents.map((a) => ({
          id: a.name,
          label: a.name,
          content: <AgentCard agent={a} />,
        }))}
      />
    </section>
  );
}
