"use client";
import Link from "next/link";
import { SortableGroup } from "./sortable";
import { ArrowUpRight } from "lucide-react";
import { consoleAgents, type ConsoleAgent } from "@/lib/console-data";
import {
  VALIDATION_LABEL,
  blockingReasons,
  percentOf,
  roleCorrectness,
  replayKind,
  share,
  topEntries,
  type AgentEntry,
  type ModelValidation,
  type RoleAnalysis,
  type RunDetail,
} from "@/lib/agents-api";
import { useAgents } from "./use-agents";
import { AgentBadge, PanelHeading } from "./ui";

// Roles that decide or record rather than assess: their figure is how many
// replay decisions passed through them, not a share of usable findings.
const STAGES = new Set(["COMMANDER", "SENTINEL", "LEDGER"]);

function stageFacts(entry: AgentEntry, run: RunDetail | null) {
  const summary = run?.summary;
  const decisions = summary?.decisions ?? 0;
  if (entry.name === "COMMANDER") {
    const [top] = topEntries(summary?.commander, 1);
    return {
      evaluated: decisions,
      usable: decisions,
      top,
      unit: "Entscheidungen koordiniert",
    };
  }
  if (entry.name === "SENTINEL") {
    const [top] = topEntries(summary?.sentinel_reasons, 1);
    return {
      evaluated: decisions,
      usable: decisions,
      top,
      unit: "Anfragen geprüft",
    };
  }
  const verified = run?.integrity.verified ? (run.integrity.decisions ?? 0) : 0;
  return {
    evaluated: decisions,
    usable: verified,
    top: ["Hash-Kette verifiziert", verified] as [string, number],
    unit: "Einträge protokolliert",
  };
}

// The analytical layer (pipeline v5): what the role could judge, what blocked
// it, and its newest judgement. Analytical only: never a trade release.
function AnalysisFacts({
  item,
  tone,
}: {
  item: RoleAnalysis | undefined;
  tone: string;
}) {
  if (!item) {
    return (
      <p className="agent-analysis-empty" data-analysis="absent">
        Analyse-Schicht: in diesem Lauf nicht enthalten (vor Pipeline v5).
      </p>
    );
  }
  const judging = item.judging !== false;
  const percent = share(item.assessed, item.evaluated);
  const blocked = blockingReasons(item, 1)[0];
  const latest = item.latest_assessed;
  const missing = latest?.evidence_missing ?? item.capabilities?.needs ?? [];
  return (
    <div className="agent-analysis" data-analysis="present">
      {judging ? (
        <>
          <div className="agent-meter">
            <div className={`meter tone-${tone}`}>
              <i style={{ width: `${percent}%` }} />
            </div>
            <span>{percent}%</span>
          </div>
          <div className="metric-caption">
            Analytisch beurteilt ({item.assessed}/{item.evaluated}) · keine
            Handelsfreigabe
          </div>
        </>
      ) : (
        <div className="metric-caption">
          {item.capabilities?.analyses[0] ?? "zeichnet auf"} · beurteilt nicht
        </div>
      )}
      <dl className="agent-analysis-facts">
        <div>
          <dt>Letzte belegte Analyse</dt>
          <dd title={latest?.as_of}>
            {latest ? `${latest.judgement} (${latest.basis ?? "—"})` : "—"}
          </dd>
        </div>
        {judging ? (
          <div>
            <dt>Häufigste Enthaltung</dt>
            <dd title={blocked?.[0]}>
              {blocked ? `${blocked[0]} (${blocked[1]})` : "—"}
            </dd>
          </div>
        ) : null}
        <div>
          <dt>Fehlende Evidenz</dt>
          <dd title={missing.join(", ")}>
            {missing.length ? missing.slice(0, 2).join(", ") : "—"}
          </dd>
        </div>
      </dl>
    </div>
  );
}

// Correctness against independent hold-out labels and the model's status,
// apart from coverage. A role without labelled tasks shows none.
function QualityLine({
  name,
  model,
}: {
  name: string;
  model: ModelValidation | null | undefined;
}) {
  const report =
    model?.state === "EVALUATED_OFFLINE" ? model.report : undefined;
  const items = roleCorrectness(report, name);
  const role = report?.roles[name];
  return (
    <div className="agent-quality-line" data-quality={name}>
      <span>
        Korrektheit (Hold-out):{" "}
        {items.length
          ? items.map((item) => percentOf(item.accuracy)).join(" · ")
          : "—"}
      </span>
      <span>
        Lokales Modell:{" "}
        {!report
          ? "nicht evaluiert"
          : role?.model_added_value === "DEMONSTRATED"
            ? "Zusatznutzen offline · aus"
            : role?.families.length
              ? "kein Zusatznutzen · aus"
              : "nicht zuständig"}
      </span>
    </div>
  );
}

export function AgentCard({
  agent,
  entry,
  run,
  model,
}: {
  agent: ConsoleAgent;
  entry: AgentEntry;
  run: RunDetail | null;
  model?: ModelValidation | null;
}) {
  const validation = entry.state.offline_validation;
  const validated = validation.state === "OFFLINE_VALIDATED_REAL_DATA";
  const stage = STAGES.has(entry.name);
  const summary = run?.summary;
  const facts = stage
    ? stageFacts(entry, run)
    : {
        evaluated: summary?.agent_evaluated?.[entry.name] ?? 0,
        usable: summary?.agent_usable?.[entry.name] ?? 0,
        top: topEntries(summary?.agent_verdicts?.[entry.name], 1)[0],
        unit: "Fälle bewertet",
      };
  const percent = share(facts.usable, facts.evaluated);
  return (
    <article className="agent-card">
      <div className="agent-title">
        <AgentBadge agent={agent} />
        <div>
          <h3>{entry.name}</h3>
          <p title={entry.role}>{entry.role}</p>
        </div>
      </div>
      <div
        className="agent-state"
        title={validation.basis}
        data-validation={validation.state}
      >
        <i className={`dot ${validated ? "green" : "slate"}`} />
        {VALIDATION_LABEL[validation.state]}
      </div>
      {validated ? (
        <>
          <div className="agent-meter">
            <div className={`meter tone-${agent.tone}`}>
              <i style={{ width: `${percent}%` }} />
            </div>
            <span>{percent}%</span>
          </div>
          <div className="metric-caption">
            {stage ? "Offline durchlaufen" : "Offline-Befund verwertbar"}
          </div>
          <dl className="agent-metrics">
            <div>
              <dt>{facts.unit}</dt>
              <dd>{facts.evaluated}</dd>
            </div>
            <div>
              <dt>
                {stage ? "Durchlaufen" : "Verwertbar"} <b>{facts.usable}</b>
              </dt>
              <dd>
                {stage ? "Offen" : "Unklar"}{" "}
                <b>{Math.max(facts.evaluated - facts.usable, 0)}</b>
              </dd>
            </div>
          </dl>
          <div className="last-action">
            <span>Häufigster Befund</span>
            <strong title={facts.top?.[0]}>
              {facts.top ? `${facts.top[0]} (${facts.top[1]})` : "—"}
            </strong>
          </div>
          <AnalysisFacts
            item={summary?.analysis?.roles?.[entry.name]}
            tone={agent.tone}
          />
          <QualityLine name={entry.name} model={model} />
        </>
      ) : (
        <p className="agent-card-empty">
          Kein verifizierter Offline-Lauf. Es werden keine Ersatzwerte gezeigt.
        </p>
      )}
      <Link
        className="agent-status-link"
        href={`/agents#${entry.name.toLowerCase()}`}
      >
        Fähigkeiten und Evidenz <ArrowUpRight size={12} aria-hidden="true" />
      </Link>
    </article>
  );
}

export function AgentOverview() {
  const loaded = useAgents();
  return (
    <section
      className="panel agent-overview"
      id="agents"
      data-source="offline"
      lang="de"
    >
      <PanelHeading title="Agent Overview">
        <span className="agent-overview-subtitle">
          10 Spezialisten- und Dienstrollen
        </span>
        <span className="offline-label">
          {loaded.state === "ready"
            ? replayKind(loaded.run?.manifest.config)
            : "OFFLINE-REPLAY"}
        </span>
        {loaded.state === "ready" && loaded.run?.summary?.analysis ? (
          <span
            className="agents-notice"
            title={loaded.run.summary.analysis.model?.reason}
          >
            Modelle: {loaded.run.summary.analysis.model?.state ?? "NOT_RUN"} ·
            Provider-Aufrufe{" "}
            {loaded.run.summary.analysis.resources?.provider_calls ?? 0} ·
            Credits{" "}
            {loaded.run.summary.analysis.resources?.reserved_credits ?? 0}
          </span>
        ) : null}
        <span className="agents-notice">
          aufgezeichnete Daten · keine Live-Aktivität · kein Agent läuft
        </span>
      </PanelHeading>
      {loaded.state === "loading" ? (
        <p className="solana-panel-state" role="status">
          Lade Agenten-Registry …
        </p>
      ) : loaded.state === "error" ? (
        <p className="solana-panel-state" data-tone="error" role="status">
          Agenten-Registry nicht erreichbar ({loaded.message}). Es werden keine
          Ersatzwerte gezeigt.
        </p>
      ) : (
        <SortableGroup
          group="agents"
          className="agent-grid"
          label="Agentenkarten umsortieren"
          items={consoleAgents.flatMap((agent) => {
            const entry = loaded.registry.agents.find(
              (item) => item.name === agent.name,
            );
            return entry
              ? [
                  {
                    id: agent.name,
                    label: agent.name,
                    content: (
                      <AgentCard
                        agent={agent}
                        entry={entry}
                        run={loaded.run}
                        model={loaded.model}
                      />
                    ),
                  },
                ]
              : [];
          })}
        />
      )}
    </section>
  );
}
