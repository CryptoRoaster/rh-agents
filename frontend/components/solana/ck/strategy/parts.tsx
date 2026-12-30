"use client";
import { useState, type ReactNode } from "react";
import Link from "next/link";
import { short } from "@/lib/cockpit";
import {
  code,
  FILTER_NAME,
  FILTER_TEXT,
  FILTERS,
  signed,
  SERIES,
  tone,
  type Figures,
  type FilterKey,
  type Interval,
  type Missing,
  type StrategyId,
} from "@/lib/strategy";
import type { Polled } from "../../use-poll";
import { Failed, Loading } from "../ui";
import type { Navigation } from "./area";

// Small pieces the research page and its side panel share.

export function Letter({ id }: { id: StrategyId }) {
  return (
    <span
      className="sr-letter"
      style={{ "--c": SERIES[id].color } as React.CSSProperties}
      aria-hidden="true"
    >
      {SERIES[id].letter}
    </span>
  );
}

export function Dot({ id }: { id: StrategyId }) {
  return (
    <span
      className="sr-dot"
      data-baseline={id === "M" ? "" : undefined}
      style={{ "--c": SERIES[id].color } as React.CSSProperties}
      aria-hidden="true"
    />
  );
}

export function Money({
  value,
  digits = 3,
}: {
  value: number | null | undefined;
  digits?: number;
}) {
  return (
    <b className="sr-value" data-tone={tone(value)}>
      {signed(value, digits)}
    </b>
  );
}

export function Segments<T extends string>({
  options,
  value,
  onChange,
  label,
  closed = {},
}: {
  options: readonly (readonly [T, string])[];
  value: T;
  onChange: (value: T) => void;
  label: string;
  // Options that can not be answered now, each with the reason.
  closed?: Partial<Record<T, string>>;
}) {
  return (
    <div className="sr-seg" role="group" aria-label={label}>
      {options.map(([key, text]) => (
        <button
          key={key}
          type="button"
          aria-pressed={key === value}
          disabled={closed[key] !== undefined && key !== value}
          title={closed[key]}
          onClick={() => onChange(key)}
        >
          {text}
        </button>
      ))}
    </div>
  );
}

// One page filter as a select; its value lives in the URL.
export function Choice({ name, nav }: { name: FilterKey; nav: Navigation }) {
  return (
    <label>
      {FILTER_NAME[name]}
      <select
        value={nav.filters[name]}
        onChange={(event) => nav.set({ [name]: event.target.value })}
      >
        {FILTERS[name].map((key) => (
          <option key={key} value={key}>
            {FILTER_TEXT[name][key]}
          </option>
        ))}
      </select>
    </label>
  );
}

export function Stat({ label, value }: { label: string; value: ReactNode }) {
  return (
    <span className="sr-stat">
      <small>{label}</small>
      <b>{value}</b>
    </span>
  );
}

export function Metric({
  label,
  value,
  hint,
}: {
  label: ReactNode;
  value: ReactNode;
  hint?: string;
}) {
  return (
    <div className="sr-metric">
      <span>
        {label}
        {hint ? <small>{hint}</small> : null}
      </span>
      <b>{value}</b>
    </div>
  );
}

export function Track({
  part,
  whole,
  color,
}: {
  part: number;
  whole: number;
  color: string;
}) {
  return (
    <div className="sr-track" aria-hidden="true">
      {part > 0 ? (
        <div
          style={{
            width: `${whole ? Math.min(100, (part / whole) * 100) : 0}%`,
            background: color,
          }}
        />
      ) : null}
    </div>
  );
}

export function Box({
  title,
  aside,
  children,
}: {
  title: ReactNode;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="sr-box">
      <header>
        <h2>{title}</h2>
        {aside}
      </header>
      {children}
    </section>
  );
}

// The 90 % interval of the mean per position, or why there is none.
export function intervalText(value: Interval | undefined): string {
  if (!value) return "–";
  if (value.status === "COMPUTED")
    return `${signed(value.low, 4)} bis ${signed(value.high, 4)}`;
  if (value.status === "BASELINE") return "Vergleichsbasis";
  return `nicht berechenbar: ${code(value.reason)}`;
}

export function figuresNote(figures: Figures): string {
  if (figures.positions === 0) return "Keine bewertete Position";
  return `${figures.positions} Positionen, ${figures.tokens ?? 0} Token, ${figures.days ?? 0} ${figures.days === 1 ? "Handelstag" : "Handelstage"}`;
}

// Keeps the last answer on screen (dimmed) while a changed filter loads, so the
// page does not jump. The dimmed state is announced as busy.
export function Kept<T extends { available: boolean }>({
  polled,
  what,
  children,
}: {
  polled: Polled<T>;
  what: string;
  children: (data: Extract<T, { available: true }>) => ReactNode;
}) {
  const [kept, setKept] = useState<T | null>(null);
  if (polled.state === "ready" && polled.data !== kept) setKept(polled.data);
  if (polled.state === "error")
    return <Failed what={what} message={polled.message} />;
  const data = polled.state === "ready" ? polled.data : kept;
  if (data === null) return <Loading what={what} />;
  if (!data.available)
    return <NotReady reason={(data as unknown as Missing).reason} />;
  return (
    <div
      className="sr-kept"
      aria-busy={polled.state === "loading"}
      data-busy={polled.state === "loading" ? "" : undefined}
    >
      {children(data as Extract<T, { available: true }>)}
    </div>
  );
}

function NotReady({ reason }: { reason: string }) {
  const schema = /^WALLET_SCHEMA_BELOW_(\d+)/.exec(reason)?.[1];
  const text = reason.startsWith("NO_FROZEN_PROTOCOL")
    ? "Diese Auswertung ist noch nicht aktiviert. Es gibt noch keine Ergebnisse."
    : schema
      ? `Die Wallet-Datenbank kennt die nötigen Tabellen noch nicht (Schema ${schema} nötig).`
      : reason.startsWith("WALLET_SCHEMA")
        ? "Die Wallet-Datenbank kennt die nötigen Tabellen noch nicht."
        : "Die Wallet-Datenbank ist nicht verbunden.";
  return (
    <div className="ck-state" role="status">
      <strong>Noch keine Auswertung.</strong> {text}
    </div>
  );
}

// A wallet opens in the panel (filters stay); the full profile is one link away.
export function WalletButton({
  address,
  onOpen,
}: {
  address: string;
  onOpen: (address: string) => void;
}) {
  return (
    <button
      type="button"
      className="sr-link sr-mono"
      title={address}
      aria-label={`Wallet ${address} öffnen`}
      onClick={() => onOpen(address)}
    >
      {short(address)}
    </button>
  );
}

// A token opens its signals in the panel; the cockpit links to no outside site.
export function TokenButton({
  mint,
  onOpen,
}: {
  mint: string;
  onOpen: (mint: string) => void;
}) {
  return (
    <button
      type="button"
      className="sr-link sr-mono"
      title={mint}
      aria-label={`Signale des Tokens ${mint} zeigen`}
      onClick={() => onOpen(mint)}
    >
      {short(mint)}
    </button>
  );
}

export function WalletProfileLink({
  address,
  back,
}: {
  address: string;
  back: string;
}) {
  return (
    <Link
      href={`/solana/wallets?wallet=${address}&zurueck=${encodeURIComponent(back)}`}
    >
      Vollständiges Profil in Wallet Intelligence →
    </Link>
  );
}

export function Pager({
  offset,
  limit,
  total,
  onChange,
}: {
  offset: number;
  limit: number;
  total: number;
  onChange: (offset: number) => void;
}) {
  if (total <= limit) return null;
  return (
    <div className="sr-pager">
      <button
        type="button"
        disabled={offset === 0}
        onClick={() => onChange(Math.max(0, offset - limit))}
      >
        Zurück
      </button>
      <span>
        {offset + 1} bis {Math.min(total, offset + limit)} von {total}
      </span>
      <button
        type="button"
        disabled={offset + limit >= total}
        onClick={() => onChange(offset + limit)}
      >
        Weiter
      </button>
    </div>
  );
}
