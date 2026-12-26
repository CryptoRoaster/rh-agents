"use client";
import type { ReactNode } from "react";
import {
  EVIDENCE_LABEL,
  type Evidence,
  label,
  num,
  percent,
} from "@/lib/cockpit";
import type { Polled } from "../use-poll";

// Shared building blocks of the cockpit: every value carries its evidence
// class as colour AND text, so meaning never depends on colour alone.

export function Panel({
  title,
  id,
  aside,
  children,
}: {
  title: string;
  id?: string;
  aside?: ReactNode;
  children: ReactNode;
}) {
  const headingId = id ? `${id}-title` : undefined;
  return (
    <section className="ck-panel" aria-labelledby={headingId} id={id}>
      <header>
        <h2 id={headingId}>{title}</h2>
        {aside}
      </header>
      {children}
    </section>
  );
}

export function Figure({
  value,
  label: text,
  hint,
  evidence,
}: {
  value: ReactNode;
  label: string;
  hint?: ReactNode;
  evidence: Evidence;
}) {
  return (
    <div className="ck-figure" data-evidence={evidence}>
      <span className="ck-figure-value">{value}</span>
      <span className="ck-figure-label">{text}</span>
      <span className="ck-figure-hint">
        {EVIDENCE_LABEL[evidence]}
        {hint ? <>. {hint}</> : null}
      </span>
    </div>
  );
}

export function Figures({ children }: { children: ReactNode }) {
  return <div className="ck-figures">{children}</div>;
}

export function Tag({
  evidence,
  children,
}: {
  evidence: Evidence;
  children: ReactNode;
}) {
  return (
    <span className="ck-tag" data-evidence={evidence}>
      {children}
    </span>
  );
}

export function EvidenceLegend({ only }: { only?: Evidence[] }) {
  const items = (only ?? (Object.keys(EVIDENCE_LABEL) as Evidence[])).map(
    (key) => (
      <Tag key={key} evidence={key}>
        {EVIDENCE_LABEL[key]}
      </Tag>
    ),
  );
  return (
    <div className="ck-legend" aria-label="Legende der Evidenzklassen">
      {items}
    </div>
  );
}

// A whole split into evidence classes: bar plus a readable list.
export function Breakdown({
  parts,
  caption,
}: {
  parts: { key: string; value: number; evidence: Evidence; text?: string }[];
  caption: string;
}) {
  const total = parts.reduce((sum, part) => sum + part.value, 0);
  return (
    <figure style={{ margin: 0, display: "grid", gap: 10 }}>
      <div className="ck-stack" aria-hidden="true">
        {parts
          .filter((part) => part.value > 0)
          .map((part) => (
            <span
              key={part.key}
              data-evidence={part.evidence}
              style={{ width: `${(part.value / (total || 1)) * 100}%` }}
            />
          ))}
      </div>
      <figcaption className="ck-note">{caption}</figcaption>
      <ul
        style={{
          listStyle: "none",
          margin: 0,
          padding: 0,
          display: "grid",
          gap: 6,
        }}
      >
        {parts.map((part) => (
          <li
            key={part.key}
            style={{ display: "flex", gap: 10, alignItems: "baseline" }}
          >
            <Tag evidence={part.evidence}>{part.text ?? label(part.key)}</Tag>
            <strong>{num(part.value)}</strong>
            <span className="ck-note">{percent(part.value, total)}</span>
          </li>
        ))}
      </ul>
    </figure>
  );
}

export function Facts({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="ck-facts">
      {items.map(([term, value]) => (
        <div key={term} style={{ display: "contents" }}>
          <dt>{term}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Details({
  summary,
  children,
}: {
  summary: string;
  children: ReactNode;
}) {
  return (
    <details>
      <summary>{summary}</summary>
      <div>{children}</div>
    </details>
  );
}

export function Loading({ what }: { what: string }) {
  return (
    <div className="ck-state" role="status" aria-live="polite">
      <strong>{what} wird geladen …</strong>
      Daten werden aus der lokalen, schreibgeschützten Schnittstelle gelesen.
    </div>
  );
}

export function Failed({ what, message }: { what: string; message: string }) {
  return (
    <div className="ck-state" data-kind="error" role="alert">
      <strong>{what} konnte nicht gelesen werden.</strong>
      Antwort der Schnittstelle: {message}. Es werden keine Ersatzwerte
      angezeigt; „Neu laden“ versucht es erneut.
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="ck-state">{children}</div>;
}

// Renders loading, error and ready states of one read the same way everywhere.
export function Read<T>({
  polled,
  what,
  children,
}: {
  polled: Polled<T>;
  what: string;
  children: (data: T) => ReactNode;
}) {
  if (polled.state === "loading") return <Loading what={what} />;
  if (polled.state === "error")
    return <Failed what={what} message={polled.message} />;
  return <>{children(polled.data)}</>;
}

export function Table({
  caption,
  head,
  children,
  stacked = false,
}: {
  caption: string;
  head: { text: string; numeric?: boolean }[];
  children: ReactNode;
  // Narrow screens: one card per row (cells carry `data-label`).
  stacked?: boolean;
}) {
  return (
    <div className={stacked ? "ck-table-wrap ck-stacked" : "ck-table-wrap"}>
      <table>
        <caption className="ck-sr">{caption}</caption>
        <thead>
          <tr>
            {head.map((cell) => (
              <th
                key={cell.text}
                scope="col"
                className={cell.numeric ? "ck-num" : undefined}
              >
                {cell.text}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

// Which run the numbers below belong to; a mixed view is said loudly.
export function SelectionNote({
  selection,
}: {
  selection: { scope: "RUN" | "ALL"; label: string; run_id: string | null };
}) {
  if (selection.scope === "ALL")
    return (
      <div className="ck-banner" data-tone="warn" role="note">
        <strong>Alle Läufe zusammen.</strong>
        Werte verschiedener Läufe sind hier summiert. Für getrennte Werte oben
        einen einzelnen Lauf wählen.
      </div>
    );
  return (
    <div className="ck-banner" role="note">
      <strong>Lauf {selection.label}</strong>
      <span>
        Nur Launches, die in diesem Beobachtungsfenster zuerst erkannt wurden.
      </span>
    </div>
  );
}
