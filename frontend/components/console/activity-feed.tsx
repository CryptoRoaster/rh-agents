"use client";
import { useState } from "react";
import { consoleAgents } from "@/lib/console-data";
import { clock, num } from "@/lib/cockpit";
import { actorTone, eventKind, eventText } from "@/lib/operations";
import { operationsProblem, useOperations, usePilotView } from "./operations";
import { PanelHeading, StatusBadge } from "./ui";

const TONES = {
  info: "blue",
  success: "green",
  warning: "orange",
  danger: "red",
} as const;

// The chosen pilot's recorded events, newest first: what the runner took in,
// what the roles found and what the virtual books did. A running pilot's
// events are its interim state; a finished pilot's are its record.
export function ActivityFeed() {
  const [filter, setFilter] = useState("all");
  const ops = useOperations();
  const view = usePilotView();
  const problem = operationsProblem(ops);
  const timeline = view?.timeline;
  const live = view?.live && !view.live.problem;
  const events = (timeline?.events ?? []).filter(
    (e) => filter === "all" || e.actor === filter,
  );
  return (
    <section className="panel activity-panel" id="activity" data-source="pilot">
      <PanelHeading title="Aktivität">
        <span
          className={live && !view?.live?.stale ? "real-label" : "subtle-label"}
        >
          {live
            ? view?.live?.stale
              ? "Zwischenstand veraltet"
              : "LIVE · vorläufig"
            : "aufgezeichnet"}
        </span>
        <select
          aria-label="Aktivität nach Akteur filtern"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        >
          <option value="all">Alle Akteure</option>
          <option value="RUNNER">Runner</option>
          <option value="PAPER">Paper-Bücher</option>
          {consoleAgents.map((a) => (
            <option key={a.name}>{a.name}</option>
          ))}
        </select>
      </PanelHeading>
      {problem || !timeline ? (
        <p className="solana-panel-state" role="status">
          {problem ?? "Keine Ereignisse aufgezeichnet."}
        </p>
      ) : (
        <>
          <div
            className="activity-list"
            role="list"
            aria-label="Ereignisse, neueste zuerst"
          >
            {events.length ? (
              events.map((e, index) => {
                const agent = consoleAgents.find((x) => x.name === e.actor);
                return (
                  <div
                    className="activity-item"
                    role="listitem"
                    key={`${e.at}-${e.kind}-${index}`}
                    data-kind={e.kind}
                  >
                    <time dateTime={e.at}>{clock(e.at)}</time>
                    <span
                      className={`agent-tag tone-${agent?.tone ?? actorTone(e.actor)}`}
                    >
                      {e.actor === "RUNNER"
                        ? "Runner"
                        : e.actor === "PAPER"
                          ? "Paper"
                          : e.actor}
                    </span>
                    <span className="activity-message" title={eventText(e)}>
                      <strong>{eventKind(e.kind)}</strong> · {eventText(e)}
                    </span>
                    <StatusBadge tone={TONES[e.tone] ?? "blue"}>
                      {e.tone === "danger"
                        ? "NEIN"
                        : e.tone === "warning"
                          ? "OFFEN"
                          : e.tone === "success"
                            ? "OK"
                            : "INFO"}
                    </StatusBadge>
                  </div>
                );
              })
            ) : (
              <p className="solana-panel-state" role="status">
                Keine Ereignisse für diesen Filter.
              </p>
            )}
          </div>
          <div className="table-caption">
            {num(timeline.events.length)} von {num(timeline.total)} Ereignissen
            {timeline.truncated
              ? ` · von ${num(timeline.counts.TOKEN_DISCOVERED ?? 0)} Entdeckungen die neuesten ${num(
                  timeline.discoveries_shown,
                )}`
              : ""}
            {" · "}Quelle: Laufjournal und Auswertung des Piloten
          </div>
        </>
      )}
    </section>
  );
}
