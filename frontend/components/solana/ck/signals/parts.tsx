"use client";
import { useState, useSyncExternalStore, type ReactNode } from "react";
import { Star } from "lucide-react";
import { signed, tone } from "@/lib/strategy";
import {
  COLUMN,
  noWatchlist,
  onWatchlist,
  readWatchlist,
  STRATEGY,
  toggleWatched,
  WATCH_LIMIT,
  type Answer,
  type ColumnId,
  type Filters,
  type Shape,
  type StrategyId,
  type Tab,
  type View,
} from "@/lib/signals";
import { useCockpit } from "../shell";
import { usePoll, type Polled } from "../../use-poll";
import { Failed, Loading } from "../ui";

export interface Nav {
  filters: Filters;
  view: View;
  open: string | null; // the signal shown in the side panel
  tab: Tab;
  picked: string | null; // the signal chosen on the radar
  sort: string;
  descending: boolean;
  page: number;
  get: (key: string) => string;
  // `push` adds a step to the browser history (a panel or view that opens).
  set: (values: Record<string, string>, push?: boolean) => void;
}

// Read again with the overview, so the lists never contradict the cards above.
export function useLive<T>(path: string | null, every: number | null = 60_000) {
  const { version } = useCockpit();
  return usePoll<T>(path, every, version);
}

export function useWatchlist(): string[] {
  return useSyncExternalStore(onWatchlist, readWatchlist, noWatchlist);
}

export function WatchButton({ mint, name }: { mint: string; name: string }) {
  const on = useWatchlist().includes(mint);
  return (
    <button
      type="button"
      className="sr-icon si-star"
      aria-pressed={on}
      aria-label={`${name} ${on ? "von der Merkliste nehmen" : "auf die Merkliste setzen"}`}
      title={on ? "Auf der Merkliste" : "Merken (nur in diesem Browser)"}
      onClick={(event) => {
        event.stopPropagation();
        if (!toggleWatched(mint))
          window.alert(
            `Die Merkliste ist voll (${WATCH_LIMIT} Token). Bitte zuerst einen Eintrag entfernen.`,
          );
      }}
    >
      <Star size={17} fill={on ? "currentColor" : "none"} aria-hidden="true" />
    </button>
  );
}

export function StrategyMark({ id }: { id: StrategyId }) {
  return (
    <span
      className="sr-letter"
      style={{ "--c": STRATEGY[id].color } as React.CSSProperties}
      title={STRATEGY[id].name}
      aria-hidden="true"
    >
      {id}
    </span>
  );
}

export function StrategyText({ id }: { id: StrategyId }) {
  return (
    <span className="si-strategy">
      <StrategyMark id={id} /> <span>{STRATEGY[id].name}</span>
    </span>
  );
}

// The mark of a column, the same on the radar, in its legend and in the lists.
export function Mark({
  shape,
  color,
  size = 6,
}: {
  shape: Shape;
  color: string;
  size?: number;
}) {
  const s = size;
  if (shape === "diamond")
    return (
      <path
        d={`M0 ${-s * 1.2}L${s * 1.2} 0L0 ${s * 1.2}L${-s * 1.2} 0Z`}
        fill={color}
      />
    );
  if (shape === "triangle")
    return (
      <path
        d={`M0 ${-s * 1.2}L${s * 1.15} ${s * 0.9}L${-s * 1.15} ${s * 0.9}Z`}
        fill={color}
      />
    );
  if (shape === "square")
    return (
      <rect x={-s} y={-s} width={2 * s} height={2 * s} rx={1.5} fill={color} />
    );
  if (shape === "ring")
    return (
      <circle r={s * 0.9} fill="none" stroke={color} strokeWidth={s * 0.5} />
    );
  if (shape === "cross")
    return (
      <path
        d={`M${-s * 0.8} ${-s * 0.8}L${s * 0.8} ${s * 0.8}M${s * 0.8} ${-s * 0.8}L${-s * 0.8} ${s * 0.8}`}
        stroke={color}
        strokeWidth={s * 0.5}
        strokeLinecap="round"
      />
    );
  return <circle r={s} fill={color} />;
}

export function ColumnMark({ id }: { id: ColumnId }) {
  return (
    <svg width="14" height="14" viewBox="-7 -7 14 14" aria-hidden="true">
      <Mark shape={COLUMN[id].shape} color={COLUMN[id].color} size={5} />
    </svg>
  );
}

export function StateBadge({
  column,
  text,
}: {
  column: ColumnId;
  text: string;
}) {
  return (
    <span className="si-badge" data-column={column}>
      <ColumnMark id={column} /> {text}
    </span>
  );
}

export function StatusBadge({
  status,
  text,
}: {
  status: string;
  text: string;
}) {
  const kind =
    status === "PASS" ? "ok" : status === "REJECTED" ? "bad" : "open";
  return (
    <span className="si-badge" data-kind={kind}>
      {text}
    </span>
  );
}

export function Amount({
  value,
  digits = 4,
}: {
  value: number | null | undefined;
  digits?: number;
}) {
  if (value === null || value === undefined)
    return <span className="sr-muted">nicht berechenbar</span>;
  return (
    <b className="sr-value" data-tone={tone(value)}>
      {signed(value, digits)} SOL
    </b>
  );
}

// Keeps the last answer on screen (dimmed) while another filter loads.
export function Kept<T>({
  polled,
  what,
  of,
  children,
}: {
  polled: Polled<Answer<T>>;
  what: string;
  // What was asked for, without the moment: only an answer to the same question may
  // stand in for one that failed.
  of?: string;
  children: (data: T) => ReactNode;
}) {
  const [last, setLast] = useState<{ of?: string; data: Answer<T> } | null>(
    null,
  );
  if (polled.state === "ready" && polled.data !== last?.data)
    setLast({ of, data: polled.data });
  const kept = last?.data ?? null;
  const same = of !== undefined && last?.of === of ? kept : null;
  // A repeated read that fails keeps the last answer, and says that it is old.
  const old = polled.state === "error" ? (polled.stale ?? same) : null;
  if (polled.state === "error" && old === null)
    return <Failed what={what} message={polled.message} />;
  const data = polled.state === "ready" ? polled.data : (old ?? kept);
  if (data === null) return <Loading what={what} />;
  if (!data.available)
    return (
      <div className="ck-state" role="status">
        <strong>{what} nicht verfügbar.</strong> {data.text} Es werden keine
        Beispielwerte gezeigt.
      </div>
    );
  const busy = polled.state === "loading";
  return (
    <div className="sr-kept" aria-busy={busy} data-busy={busy ? "" : undefined}>
      {old !== null ? (
        <p className="sr-muted" role="status">
          {what}: Aktualisierung fehlgeschlagen. Gezeigt wird der letzte
          geladene Stand.
        </p>
      ) : null}
      {children(data)}
    </div>
  );
}

export function Select({
  label,
  value,
  options,
  onChange,
  all,
}: {
  label: string;
  value: string;
  options: Record<string, string>;
  onChange: (value: string) => void;
  all?: string;
}) {
  return (
    <label>
      <span>{label}</span>
      <select value={value} onChange={(event) => onChange(event.target.value)}>
        {all ? <option value="">{all}</option> : null}
        {Object.entries(options).map(([key, text]) => (
          <option key={key} value={key}>
            {text}
          </option>
        ))}
      </select>
    </label>
  );
}

export function Row({
  label,
  children,
}: {
  label: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="sr-metric">
      <span>{label}</span>
      <span className="si-row-value">{children}</span>
    </div>
  );
}
