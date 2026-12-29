"use client";
import { useState, type ReactNode } from "react";
import { awayText, type Part } from "@/lib/intelligence";
import { Failed, Loading } from "../ui";
import type { Polled } from "../../use-poll";

// Small pieces of the hub and of its operations view.

// Keeps the last answer while a repeated read is under way or fails, and says so.
export function Shown<T>({
  polled,
  what,
  children,
}: {
  polled: Polled<T>;
  what: string;
  children: (data: T) => ReactNode;
}) {
  const [last, setLast] = useState<T | null>(null);
  if (polled.state === "ready" && polled.data !== last) setLast(polled.data);
  const data = polled.state === "ready" ? polled.data : last;
  if (data === null)
    return polled.state === "error" ? (
      <Failed what={what} message={polled.message} />
    ) : (
      <Loading what={what} />
    );
  return (
    <div className="sr-kept" aria-busy={polled.state === "loading"}>
      {polled.state === "error" ? (
        <p className="sr-muted" role="status">
          {what}: Aktualisierung fehlgeschlagen. Gezeigt wird der letzte
          geladene Stand.
        </p>
      ) : null}
      {children(data)}
    </div>
  );
}

// One source of a joint answer: if it is away, only its own place says so.
export function Source<T>({
  part,
  what,
  children,
}: {
  part: Part<T> | undefined; // an older server may not know it
  what: string;
  children: (data: T & { available: true }) => ReactNode;
}) {
  if (!part?.available)
    return (
      <div className="ck-state" role="status">
        <strong>{what} nicht verfügbar.</strong>{" "}
        {awayText(part?.reason ?? "UNREADABLE")} Es werden keine Ersatzwerte
        gezeigt.
      </div>
    );
  return <>{children(part)}</>;
}

export type Tone = "ok" | "wait" | "warn" | "bad" | "off";
const TONES: Record<string, Tone> = {
  HEALTHY: "ok",
  RUNNING: "ok",
  ACTIVE: "ok",
  OK: "ok",
  WAITING_FOR_BUDGET: "wait",
  DEGRADED: "warn",
  STALE: "warn",
  UNKNOWN: "warn",
  WAITING_FOR_DATA: "wait",
  OVERDUE: "warn",
  SUSPENDED_LOW_SPACE: "bad",
  FAILED: "bad",
  DOWN: "bad",
};
export const toneOf = (state: string): Tone => TONES[state] ?? "off";

export function State({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span className="hb-state" data-state={tone}>
      <i aria-hidden="true" />
      {children}
    </span>
  );
}

// A share as a thin bar; the number always stands beside it.
export function Meter({
  value,
  tone = "ok",
}: {
  value: number | null;
  tone?: Tone;
}) {
  const width = value === null ? 0 : Math.max(0, Math.min(1, value)) * 100;
  return (
    <span className="hb-meter" data-state={tone} aria-hidden="true">
      <i style={{ width: `${width}%` }} />
    </span>
  );
}
