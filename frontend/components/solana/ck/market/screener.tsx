"use client";
import { useEffect, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  ChevronRight,
  RotateCcw,
  SlidersHorizontal,
  Star,
} from "lucide-react";
import {
  age,
  amount,
  CHOICES,
  cleanQuery,
  count,
  MAIN_CHOICES,
  moment,
  MORE_CHOICES,
  neutral,
  PAGE,
  QUICK,
  signedShare,
  SORTS,
  title,
  tone,
  word,
  type ChoiceKey,
  type MarketRow,
  type Query,
  type Screener,
} from "@/lib/market";
import { Pager } from "../strategy/parts";
import type { MarketNavigation } from "./area";
import {
  CheckPill,
  None,
  Score,
  StarButton,
  TokenBadge,
  TokenName,
} from "./parts";

type Ready = Extract<Screener, { available: true }>;

// --- cells ------------------------------------------------------------------------------

function Money({
  usd,
  own,
  quote,
  why,
  partial,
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
  return (
    <span
      title={partial ? "Mindestens: nicht durchgehend beobachtet" : undefined}
    >
      {partial ? "≥ " : ""}
      {text}
    </span>
  );
}

export function Spark({ row }: { row: MarketRow }) {
  const values = row.spark ?? [];
  const known = values.filter((v): v is number => v !== null);
  if (known.length < 2) return null;
  const low = Math.min(...known);
  const span = Math.max(...known) - low || 1;
  const parts: string[][] = [[]];
  values.forEach((v, i) => {
    if (v === null) return void (parts.at(-1)!.length && parts.push([]));
    parts
      .at(-1)!
      .push(
        `${((i * 70) / (values.length - 1)).toFixed(1)},${(20 - (17 * (v - low)) / span).toFixed(1)}`,
      );
  });
  return (
    <svg
      className="mi-spark"
      viewBox="0 0 70 22"
      data-tone={tone(row.price_change_1h ?? row.seen_change)}
      aria-hidden="true"
    >
      {parts
        .filter((p) => p.length > 0)
        .map((p) =>
          p.length === 1 ? (
            <circle
              key={p[0]}
              cx={p[0].split(",")[0]}
              cy={p[0].split(",")[1]}
              r="1.6"
            />
          ) : (
            <polyline key={p[0]} points={p.join(" ")} />
          ),
        )}
    </svg>
  );
}

function Change({ row }: { row: MarketRow }) {
  const now = row.price_change_1h;
  const value = now ?? row.seen_change;
  return (
    <span className="mi-change">
      <Spark row={row} />
      {value === null ? (
        <None why="Zu wenige belegte Kurse" />
      ) : (
        <span>
          <b data-tone={tone(value)}>{signedShare(value)}</b>
          {now === null ? <small>{moment(row.seen_end)}</small> : null}
        </span>
      )}
    </span>
  );
}

// Twelve unobserved intervals are not "0 von 12": the last observed hour stands in,
// marked with its time.
function Active({ row }: { row: MarketRow }) {
  const current = row.active_1h !== null && (row.unknown_1h ?? 12) < 12;
  const value = current ? row.active_1h : row.seen_active;
  const unknown = current ? row.unknown_1h : row.seen_unknown;
  if (value === null || (unknown ?? 12) >= 12)
    return <None why="In keiner Stunde beobachtet" />;
  return (
    <span
      className="mi-active"
      title={unknown ? `${unknown} von 12 Intervallen nicht belegt` : undefined}
    >
      <span>
        {unknown ? "≥ " : ""}
        {value}/12
      </span>
      <i data-on={value >= 10 ? "" : undefined} aria-hidden="true">
        <i style={{ width: `${(value / 12) * 100}%` }} />
      </i>
      {current ? null : <small>{moment(row.seen_end)}</small>}
    </span>
  );
}

function Blocks({
  value,
  unknown,
  whole,
  unit,
}: {
  value: number | null;
  unknown: number | null;
  whole: number;
  unit: string;
}) {
  if (value === null || (unknown ?? whole) >= whole)
    return <None why={`Keine der ${whole} ${unit} beobachtet`} />;
  return (
    <span
      title={
        unknown ? `${unknown} von ${whole} ${unit} nicht belegt` : undefined
      }
    >
      {unknown ? "≥ " : ""}
      {value}/{whole}
    </span>
  );
}

const observedHour = (r: MarketRow) =>
  r.seen_end !== null && (r.seen_unknown ?? 12) < 12;

interface Column {
  key: string;
  text: string;
  sort?: string;
  // Extra columns start hidden; the reader's choice is kept in the browser.
  extra?: boolean;
  cell: (row: MarketRow) => React.ReactNode;
}
const COLUMNS: Column[] = [
  {
    key: "age",
    text: "Alter",
    sort: "age",
    cell: (r) =>
      r.token_age_seconds === null ? (
        <None why="Erstellung des Tokens nicht belegt" />
      ) : (
        <span title={`Belegt durch: ${word(r.token_age_basis)}`}>
          {age(r.token_age_seconds)}
        </span>
      ),
  },
  {
    key: "liquidity",
    text: "Liquidität",
    sort: "liquidity",
    cell: (r) => (
      <b
        title={
          r.liquidity_at
            ? `Stand ${moment(r.liquidity_at)}${r.liquidity_usd === null ? `, USD: ${word(r.liquidity_reason)}` : ""}`
            : undefined
        }
      >
        <Money
          usd={r.liquidity_usd}
          own={r.liquidity_quote}
          quote={r.quote}
          why={`Liquidität ${word(r.liquidity_reason)}`}
        />
      </b>
    ),
  },
  {
    key: "volume_1h",
    text: "Volumen 1 h",
    sort: "volume_1h",
    cell: (r) =>
      r.volume_1h === null && r.seen_volume !== null && observedHour(r) ? (
        <span>
          <Money
            usd={null}
            own={r.seen_volume}
            quote={r.quote}
            why=""
            partial={!!r.seen_unknown}
          />
          <small>{moment(r.seen_end)}</small>
        </span>
      ) : (
        <Money
          usd={r.volume_1h_usd}
          own={r.volume_1h}
          quote={r.quote}
          why="Letzte Stunde nicht beobachtet"
          partial={r.volume_1h_complete === false}
        />
      ),
  },
  {
    key: "volume_24h",
    text: "Volumen 24 h",
    sort: "volume_24h",
    cell: (r) => (
      <Money
        usd={r.volume_24h_usd}
        own={r.volume_24h}
        quote={r.quote}
        why="Letzte 24 Stunden nicht beobachtet"
        partial={r.volume_24h_complete === false}
      />
    ),
  },
  {
    key: "change",
    text: "Kurs 1 h",
    sort: "change",
    cell: (r) => <Change row={r} />,
  },
  {
    key: "active_1h",
    text: "Aktiv 1 h",
    sort: "active_1h",
    cell: (r) => <Active row={r} />,
  },
  {
    key: "active_24h",
    text: "Aktiv 24 h",
    sort: "active_24h",
    cell: (r) => (
      <Blocks
        value={r.active_24h}
        unknown={r.unknown_24h}
        whole={24}
        unit="Stunden"
      />
    ),
  },
  {
    key: "active_7d",
    text: "Aktiv 7 Tage",
    extra: true,
    cell: (r) => (
      <Blocks
        value={r.active_7d}
        unknown={r.unknown_7d}
        whole={7}
        unit="Tage"
      />
    ),
  },
  {
    key: "traders",
    text: "Händler 24 h",
    extra: true,
    cell: (r) =>
      r.traders_24h === null ? (
        <None why="Keine Händler aufgezeichnet" />
      ) : (
        count(r.traders_24h)
      ),
  },
  {
    key: "wallets",
    text: "Wallets ★",
    sort: "wallets",
    cell: (r) =>
      r.observed_wallets === null ? (
        <None why="Keine Händler aufgezeichnet" />
      ) : (
        <span
          title={
            r.observed_independent !== null &&
            r.observed_independent !== r.observed_wallets
              ? `davon ${r.observed_independent} voneinander unabhängig`
              : undefined
          }
        >
          {count(r.observed_wallets)}
        </span>
      ),
  },
  {
    key: "quality",
    text: "Datenqualität",
    extra: true,
    cell: (r) => word(r.data_quality),
  },
  {
    key: "stage",
    text: "Stufe",
    extra: true,
    cell: (r) => word(r.stage),
  },
  {
    key: "pattern",
    text: "Handelsmuster",
    extra: true,
    cell: (r) => word(r.pattern),
  },
  {
    key: "origin",
    text: "Herkunft",
    extra: true,
    cell: (r) => word(r.origin),
  },
  {
    key: "observed",
    text: "Zuletzt gesehen",
    sort: "observed",
    extra: true,
    cell: (r) => moment(r.last_observed_at),
  },
  {
    key: "check",
    text: "Prüfung",
    sort: "security",
    cell: (r) => <CheckPill value={r.check} />,
  },
  {
    key: "score",
    text: "Priorität",
    sort: "score",
    cell: (r) => (
      <span
        className="mi-prio"
        title={
          r.score_possible !== null && r.score_possible < 100
            ? `Belegbar sind derzeit ${Math.round(r.score_possible)} der 100 Punkte`
            : undefined
        }
      >
        <Score value={r.score} />
        <ChevronRight size={14} aria-hidden="true" />
      </span>
    ),
  },
];
const EXTRAS = COLUMNS.filter((c) => c.extra);
const COLUMN_KEY = "rh.market-intelligence.columns";

function useColumns(): [string[], (key: string) => void] {
  const [shown, setShown] = useState<string[]>([]);
  useEffect(() => {
    try {
      const found: unknown = JSON.parse(
        window.localStorage.getItem(COLUMN_KEY) ?? "[]",
      );
      if (Array.isArray(found))
        // eslint-disable-next-line react-hooks/set-state-in-effect
        setShown(EXTRAS.map((c) => c.key).filter((key) => found.includes(key)));
    } catch {
      // Without storage the choice lasts as long as the page.
    }
  }, []);
  const toggle = (key: string) => {
    const next = shown.includes(key)
      ? shown.filter((x) => x !== key)
      : [...shown, key];
    setShown(next);
    try {
      window.localStorage.setItem(COLUMN_KEY, JSON.stringify(next));
    } catch {
      // see above
    }
  };
  return [shown, toggle];
}

// --- filters ----------------------------------------------------------------------------

export function QuickFilters({
  query,
  watched,
  nav,
}: {
  query: Query;
  watched: number;
  nav: MarketNavigation;
}) {
  return (
    <div className="mi-chips" role="group" aria-label="Schnellfilter">
      {QUICK.map(([key, text]) => (
        <button
          key={key}
          type="button"
          aria-pressed={query.quick === key}
          onClick={() => nav.filter({ quick: key === "all" ? "" : key })}
        >
          {key === "watch" ? <Star size={13} aria-hidden="true" /> : null}
          {text}
          {key === "watch" ? ` · ${watched}` : ""}
        </button>
      ))}
    </div>
  );
}

function Search({ nav, query }: { nav: MarketNavigation; query: Query }) {
  const [text, setText] = useState(query.q);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const sent = useRef(query.q);
  // Back, forward and "Zurücksetzen" change the URL; the field follows them, but
  // never overwrites what is being typed.
  useEffect(() => {
    if (query.q !== sent.current) {
      sent.current = query.q;
      setText(query.q);
    }
  }, [query.q]);
  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current);
    },
    [],
  );
  const send = (value: string) => {
    if (timer.current) clearTimeout(timer.current);
    const next = cleanQuery(value);
    if (next === sent.current) return;
    sent.current = next;
    nav.filter({ q: next });
  };
  return (
    <input
      type="search"
      className="mi-search"
      placeholder="Token, Mint oder Pool"
      aria-label="Token, Mint oder Pool suchen"
      value={text}
      maxLength={60}
      onChange={(event) => {
        const value = event.target.value;
        setText(value);
        if (timer.current) clearTimeout(timer.current);
        timer.current = setTimeout(() => send(value), 300);
      }}
      onKeyDown={(event) => {
        if (event.key === "Enter") send(text);
      }}
    />
  );
}

function Choice({
  name,
  query,
  nav,
}: {
  name: ChoiceKey;
  query: Query;
  nav: MarketNavigation;
}) {
  return (
    <select
      aria-label={CHOICES[name].label}
      value={query[name]}
      data-set={query[name] === neutral(name) ? undefined : ""}
      onChange={(event) =>
        nav.filter({
          [name]:
            event.target.value === neutral(name) ? "" : event.target.value,
        })
      }
    >
      {CHOICES[name].options.map(([key, text]) => (
        <option key={key} value={key}>
          {text}
        </option>
      ))}
    </select>
  );
}

export function Filters({
  query,
  nav,
}: {
  query: Query;
  nav: MarketNavigation;
}) {
  const more = MORE_CHOICES.filter((key) => query[key] !== neutral(key));
  const [open, setOpen] = useState(false);
  const [shown, toggle] = nav.columns;
  const visible = open || more.length > 0;
  return (
    <>
      <div className="mi-filters">
        <Search nav={nav} query={query} />
        {MAIN_CHOICES.map((key) => (
          <Choice key={key} name={key} query={query} nav={nav} />
        ))}
        <button
          type="button"
          aria-expanded={visible}
          aria-controls="mi-more"
          onClick={() => setOpen(!visible)}
          disabled={more.length > 0}
        >
          <SlidersHorizontal size={14} aria-hidden="true" /> Mehr
          {more.length ? ` · ${more.length}` : ""}
        </button>
        <button type="button" className="mi-plain" onClick={nav.reset}>
          <RotateCcw size={14} aria-hidden="true" /> Zurücksetzen
        </button>
      </div>
      <div className="mi-filters" id="mi-more" hidden={!visible}>
        {MORE_CHOICES.map((key) => (
          <Choice key={key} name={key} query={query} nav={nav} />
        ))}
        <fieldset className="mi-columns">
          <legend>Weitere Spalten</legend>
          {EXTRAS.map((column) => (
            <label key={column.key}>
              <input
                type="checkbox"
                checked={shown.includes(column.key)}
                onChange={() => toggle(column.key)}
              />
              {column.text}
            </label>
          ))}
        </fieldset>
      </div>
      {query.wallet ? (
        <p className="mi-note">
          Nur Token, die dieses Wallet gehandelt hat:{" "}
          <span className="sr-mono sr-break">{query.wallet}</span>{" "}
          <button
            type="button"
            className="sr-link"
            onClick={() => nav.filter({ wallet: "" })}
          >
            Einschränkung aufheben
          </button>
        </p>
      ) : null}
    </>
  );
}

// --- the table ----------------------------------------------------------------------------

export function Rows({
  data,
  query,
  watchlist,
  nav,
}: {
  data: Ready;
  query: Query;
  watchlist: string[];
  nav: MarketNavigation;
}) {
  const [shown] = nav.columns;
  const columns = COLUMNS.filter((c) => !c.extra || shown.includes(c.key));
  const { sort, descending } = nav;
  const by = (key: string) =>
    nav.sortBy(key, key === sort ? !descending : key !== "symbol");
  const head = (text: string, key?: string) =>
    key ? (
      <button type="button" onClick={() => by(key)}>
        {text}
        {key === sort ? (
          descending ? (
            <ArrowDown size={12} aria-hidden="true" />
          ) : (
            <ArrowUp size={12} aria-hidden="true" />
          )
        ) : (
          <ArrowUpDown size={12} aria-hidden="true" />
        )}
      </button>
    ) : (
      text
    );
  const sorted = (key?: string) =>
    key && key === sort ? (descending ? "descending" : "ascending") : undefined;
  if (data.items.length === 0)
    return (
      <div className="ck-state" role="status">
        <strong>Kein Token passt.</strong>{" "}
        {query.quick === "watch" && watchlist.length === 0
          ? "Die Merkliste ist leer. Der Stern neben einem Token legt ihn hinein."
          : "Kein erfasster Markt erfüllt alle gewählten Bedingungen. Nicht belegte Werte erfüllen keine Bedingung."}{" "}
        <button type="button" className="sr-link" onClick={nav.reset}>
          Filter zurücksetzen
        </button>
      </div>
    );
  return (
    <>
      <label className="mi-sort">
        Sortierung
        <select
          value={`${sort}:${descending ? "desc" : "asc"}`}
          onChange={(event) => {
            const [key, order] = event.target.value.split(":");
            nav.sortBy(key, order === "desc");
          }}
        >
          {Object.entries(SORTS).flatMap(([key, text]) =>
            (["desc", "asc"] as const).map((order) => (
              <option key={`${key}:${order}`} value={`${key}:${order}`}>
                {text}, {order === "desc" ? "absteigend" : "aufsteigend"}
              </option>
            )),
          )}
        </select>
      </label>
      <table className="mi-table">
        <caption className="ck-sr">
          Token-Screener, sortiert nach {SORTS[sort]}
        </caption>
        <thead>
          <tr>
            <th scope="col" aria-sort={sorted("symbol")}>
              {head("Token", "symbol")}
            </th>
            {columns.map((c) => (
              <th key={c.key} scope="col" aria-sort={sorted(c.sort)}>
                {head(c.text, c.sort)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {data.items.map((row) => (
            <tr
              key={row.mint}
              data-mint={row.mint}
              onClick={() => nav.openToken(row.mint)}
            >
              <th scope="row">
                <span className="mi-token">
                  <StarButton
                    mint={row.mint}
                    name={title(row)}
                    watched={watchlist.includes(row.mint)}
                  />
                  <button
                    type="button"
                    className="mi-open"
                    aria-label={`${title(row)} öffnen`}
                    onClick={(event) => {
                      event.stopPropagation();
                      nav.openToken(row.mint);
                    }}
                  >
                    <TokenBadge mint={row.mint} symbol={row.symbol} />
                    <TokenName row={row} />
                  </button>
                </span>
              </th>
              {columns.map((c) => (
                <td key={c.key} data-label={c.text} data-col={c.key}>
                  {c.cell(row)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      <Pager
        offset={data.offset}
        limit={PAGE}
        total={data.total}
        onChange={nav.page}
      />
      <p className="mi-foot">
        ★ Wallets auf der Beobachtungsliste · Aktiv = 5-Minuten-Intervalle bzw.
        Stunden mit mindestens einem Trade · ≥ = mindestens, weil nicht
        durchgehend beobachtet · – = nicht belegt, nicht null · Priorität bis
        100 Punkte
      </p>
    </>
  );
}

export { useColumns };
