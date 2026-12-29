"use client";
import { useSyncExternalStore, type ReactNode } from "react";
import { Star } from "lucide-react";
import {
  amount,
  count,
  moment,
  word,
  CHECK_TEXT,
  CHECK_TONE,
  MAX_WATCHLIST,
  shortMint,
  venueText,
  type Check,
  type MarketRow,
} from "@/lib/market";
import type { Polled } from "../../use-poll";
import { Failed, Loading } from "../ui";

// Small pieces the page, the screener and the side panel share.

// --- the watchlist: kept in this browser, never sent anywhere but as a filter ---------------

const KEY = "rh.market-intelligence.watchlist";
const EMPTY: string[] = [];
const MINT = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
let held: { text: string | null; list: string[] } = { text: null, list: EMPTY };
const listeners = new Set<() => void>();

function readList(): string[] {
  let text: string | null = null;
  try {
    text = window.localStorage.getItem(KEY);
  } catch {
    return held.list; // storage is blocked: the list lives until the page closes
  }
  if (text === held.text) return held.list;
  let list: string[] = EMPTY;
  try {
    const found: unknown = JSON.parse(text ?? "[]");
    if (Array.isArray(found))
      list = [...new Set(found)]
        .filter((x): x is string => typeof x === "string" && MINT.test(x))
        .slice(0, MAX_WATCHLIST);
  } catch {
    list = EMPTY;
  }
  held = { text, list };
  return list;
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  window.addEventListener("storage", listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
}

export function toggleWatched(mint: string) {
  const list = readList();
  const next = list.includes(mint)
    ? list.filter((x) => x !== mint)
    : [...list, mint].slice(-MAX_WATCHLIST);
  const text = JSON.stringify(next);
  try {
    window.localStorage.setItem(KEY, text);
    held = { text, list: next };
  } catch {
    held = { text: held.text, list: next };
  }
  listeners.forEach((listener) => listener());
}

export function useWatchlist(): string[] {
  return useSyncExternalStore(subscribe, readList, () => EMPTY);
}

export function StarButton({
  mint,
  name,
  watched,
}: {
  mint: string;
  name: string;
  watched: boolean;
}) {
  return (
    <button
      type="button"
      className="mi-star"
      aria-pressed={watched}
      aria-label={
        watched ? `${name} von der Merkliste nehmen` : `${name} merken`
      }
      onClick={(event) => {
        event.stopPropagation();
        toggleWatched(mint);
      }}
    >
      <Star size={18} aria-hidden="true" />
    </button>
  );
}

// --- identity ---------------------------------------------------------------------------

// The same mint always gets the same badge; it carries no meaning.
export function TokenBadge({
  mint,
  symbol,
}: {
  mint: string;
  symbol: string | null;
}) {
  let hue = 0;
  for (const letter of mint) hue = (hue * 31 + letter.charCodeAt(0)) % 360;
  return (
    <span
      className="mi-badge"
      style={{ "--h": hue } as React.CSSProperties}
      aria-hidden="true"
    >
      {(symbol ?? mint).slice(0, 1).toUpperCase()}
    </span>
  );
}

export function TokenName({ row }: { row: MarketRow }) {
  return (
    <span className="mi-name">
      <b title={row.mint}>{row.symbol ?? shortMint(row.mint)}</b>
      <small>
        {venueText(row.venue)}
        {row.pools > 1 ? ` · ${row.pools} Pools` : ""}
      </small>
    </span>
  );
}

export function CheckPill({ value }: { value: Check }) {
  return (
    <span className="mi-pill" data-tone={CHECK_TONE[value]}>
      {CHECK_TEXT[value]}
    </span>
  );
}

export function Score({
  value,
  whole = false,
}: {
  value: number | null;
  whole?: boolean;
}) {
  return (
    <span className="mi-score">
      {value === null ? "–" : Math.round(value)}
      {whole ? " / 100" : ""}
    </span>
  );
}

// A value that is missing says why, on the page for assistive technology and on hover.
export function None({ why }: { why: string }) {
  return (
    <span className="mi-none" title={why}>
      –<span className="ck-sr"> {why}</span>
    </span>
  );
}

// A lower bound says so: part of the window was not observed.
export function AtLeast({
  partial,
  children,
}: {
  partial: boolean;
  children: ReactNode;
}) {
  return (
    <span
      title={partial ? "Mindestens: nicht durchgehend beobachtet" : undefined}
    >
      {partial ? "≥ " : ""}
      {children}
    </span>
  );
}

export function Money({
  usd,
  own,
  quote,
  why,
  partial = false,
}: {
  usd: number | null;
  own: number | null;
  quote: string | null;
  why: string;
  partial?: boolean;
}) {
  const text = amount(usd, own, quote);
  if (text === null) return <None why={why} />;
  if (partial && !usd && !own)
    return <None why="Kein Handel belegt, aber nicht durchgehend beobachtet" />;
  return <AtLeast partial={partial}>{text}</AtLeast>;
}

export function Volume1h({ row }: { row: MarketRow }) {
  return row.volume_1h === null &&
    row.volume_1h_usd === null &&
    row.seen_volume !== null &&
    (row.seen_unknown ?? 12) < 12 ? (
    <span>
      <Money
        usd={null}
        own={row.seen_volume}
        quote={row.quote}
        why=""
        partial={!!row.seen_unknown}
      />
      <small>{moment(row.seen_end)}</small>
    </span>
  ) : (
    <Money
      usd={row.volume_1h_usd}
      own={row.volume_1h}
      quote={row.quote}
      why="Letzte Stunde nicht beobachtet"
      partial={row.volume_1h_complete === false}
    />
  );
}

// A reading older than an hour counts nowhere; it is shown with its date.
export function Liquidity({ row }: { row: MarketRow }) {
  return (
    <span>
      <Money
        usd={row.liquidity_usd}
        own={row.liquidity_quote}
        quote={row.quote}
        why={`Liquidität ${word(row.liquidity_reason)}`}
      />
      {row.liquidity_reason === "READING_TOO_OLD" &&
      row.liquidity_quote !== null ? (
        <small>{moment(row.liquidity_at)}</small>
      ) : null}
    </span>
  );
}

// People counted in a day that was not observed throughout.
export function People({
  value,
  unknown,
}: {
  value: number | null;
  unknown: number | null;
}) {
  if (value === null || (value === 0 && unknown !== 0))
    return <None why="Letzte 24 Stunden nicht durchgehend beobachtet" />;
  return <AtLeast partial={unknown !== 0}>{count(value)}</AtLeast>;
}

// --- reading ----------------------------------------------------------------------------

export function NotReady({ reason }: { reason: string }) {
  const text = reason.startsWith("MARKET_SCHEMA")
    ? "Die Marktauswertung ist in dieser Datenbank noch nicht eingerichtet."
    : reason === "NOT_COMPUTED_YET"
      ? "Diese Auswertung wurde noch nicht berechnet."
      : "Die Wallet-Datenbank ist nicht verbunden.";
  return (
    <div className="ck-state" role="status">
      <strong>Noch keine Auswertung.</strong> {text}
    </div>
  );
}

// The last answer stays on screen while a changed filter loads (dimmed) and when a
// read fails (named as old). Only a first failure leaves nothing to show.
export function Live<T extends { available: boolean }>({
  polled,
  kept,
  moved = false,
  what,
  children,
}: {
  polled: Polled<T>;
  kept: T | null;
  moved?: boolean;
  what: string;
  children: (data: Extract<T, { available: true }>) => ReactNode;
}) {
  const data = polled.state === "ready" ? polled.data : kept;
  if (data === null)
    return polled.state === "error" ? (
      <Failed what={what} message={polled.message} />
    ) : (
      <Loading what={what} />
    );
  if (!data.available)
    return <NotReady reason={(data as unknown as { reason: string }).reason} />;
  return (
    <div
      className="mi-live"
      aria-busy={polled.state === "loading"}
      data-busy={polled.state === "loading" ? "" : undefined}
    >
      {polled.state === "error" ? (
        <p className="mi-note" data-tone="bad" role="alert">
          {what}: Aktualisierung fehlgeschlagen ({polled.message}). Gezeigt wird{" "}
          {moved
            ? "noch das Ergebnis der vorherigen Auswahl, nicht der jetzigen."
            : "der letzte gelesene Stand."}
        </p>
      ) : null}
      {children(data as Extract<T, { available: true }>)}
    </div>
  );
}
