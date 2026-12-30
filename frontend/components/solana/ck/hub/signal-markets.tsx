"use client";
import { useEffect, useState } from "react";
import Link from "next/link";
import { Search } from "lucide-react";
import { num } from "@/lib/cockpit";
import {
  decimal,
  signalsHref,
  STRATEGIES,
  tokenName,
  type StrategyId,
} from "@/lib/signals";
import {
  dayTime,
  hubPath,
  MARKET_FILTERS,
  type MarketFilter,
  type SignalMarkets as Answer,
  awayText,
} from "@/lib/intelligence";
import { Pager, Segments } from "../strategy/parts";
import { Select, StrategyMark, useLive } from "../signals/parts";
import { CheckPill, Liquidity, None } from "../market/parts";
import { Shown, Source } from "./parts";

const SORTS = {
  newest: "Neuestes Signal",
  signals: "Anzahl Signale",
  score: "Höchster Score",
  wallets: "Beteiligte Wallets",
};
const PAGE = 25;
const NO_USD =
  "Nicht wählbar: Es liegt kein belegter SOL/USD-Kurs vor, daher ist die Liquidität in USD bei keinem Markt bekannt.";

// Only markets that ever had a signal candidate, never mixed with the whole stock.
// The filters choose what is shown; they change no rule and select nothing for it.
export function SignalMarketTable({
  onOpen,
}: {
  onOpen: (mint: string) => void;
}) {
  const [filter, setFilter] = useState<MarketFilter>("all");
  const [sort, setSort] = useState("newest");
  const [offset, setOffset] = useState(0);
  const [text, setText] = useState("");
  const [q, setQ] = useState("");
  useEffect(() => {
    const id = setTimeout(() => {
      setQ(text.trim());
      setOffset(0);
    }, 300);
    return () => clearTimeout(id);
  }, [text]);
  const polled = useLive<Answer>(
    hubPath("markets", { filter, sort, q, offset, limit: PAGE }),
  );
  const [last, setLast] = useState<Answer | null>(null);
  if (polled.state === "ready" && polled.data !== last) setLast(polled.data);
  const unpriced = last?.available === true && last.usd_known === false;
  return (
    <div className="hb">
      <div className="si-filterbar hb-bar">
        <Segments
          label="Filter der Signalmärkte"
          options={MARKET_FILTERS}
          value={filter}
          closed={unpriced ? { liquid: NO_USD } : {}}
          onChange={(value) => {
            setFilter(value);
            setOffset(0);
          }}
        />
        <label className="si-search">
          <Search size={15} aria-hidden="true" />
          <input
            type="search"
            value={text}
            maxLength={60}
            placeholder="Token oder Mint suchen"
            aria-label="Signalmarkt suchen"
            onChange={(event) => setText(event.target.value)}
          />
        </label>
        <Select
          label="Sortierung"
          value={sort}
          options={SORTS}
          onChange={(value) => {
            setSort(value);
            setOffset(0);
          }}
        />
      </div>
      {unpriced ? <p className="sr-muted">USD-Filter: {NO_USD}</p> : null}
      <Shown polled={polled} what="Signalmärkte">
        {(part) => (
          <Source part={part} what="Signalmärkte">
            {(data) => (
              <>
                {data.market_missing ? (
                  <p className="sr-muted" role="status">
                    Marktdaten fehlen. {awayText(data.market_missing)} Nur
                    „Alle“ ist beantwortbar.
                  </p>
                ) : null}
                {filter === "liquid" && data.usd_known === false ? (
                  <div className="ck-state" role="status">
                    <strong>Dieser Filter ist nicht beantwortbar.</strong> Ohne
                    belegten SOL/USD-Kurs ist unbekannt, welche Märkte 250.000
                    USD erreichen. Das ist kein leeres Ergebnis.
                  </div>
                ) : data.items.length === 0 ? (
                  <div className="sr-empty">
                    Kein Signalmarkt passt zu dieser Auswahl.
                  </div>
                ) : (
                  <Rows data={data} onOpen={onOpen} />
                )}
                <p className="sr-muted">
                  {num(data.total)} von {num(data.signal_markets)} Märkten mit
                  mindestens einem Signalkandidaten.
                </p>
                <Pager
                  offset={offset}
                  limit={PAGE}
                  total={data.total}
                  onChange={setOffset}
                />
              </>
            )}
          </Source>
        )}
      </Shown>
    </div>
  );
}

function Rows({
  data,
  onOpen,
}: {
  data: Extract<Answer, { available: true }>;
  onOpen: (mint: string) => void;
}) {
  return (
    <div className="ck-table-wrap ck-stacked">
      <table>
        <thead>
          <tr>
            <th scope="col">Token</th>
            <th scope="col">Signale</th>
            <th scope="col">Strategien</th>
            <th scope="col" className="ck-num">
              Höchster Score
            </th>
            <th scope="col" className="ck-num">
              Wallets
            </th>
            <th scope="col" className="ck-num">
              Gruppen
            </th>
            <th scope="col" className="ck-num">
              Liquidität
            </th>
            <th scope="col">Prüfung</th>
            <th scope="col">Neuestes Signal</th>
          </tr>
        </thead>
        <tbody>
          {data.items.map((item) => (
            <tr key={item.mint}>
              <td data-label="Token">
                <button
                  type="button"
                  className="sr-link"
                  title={item.mint}
                  onClick={() => onOpen(item.mint)}
                >
                  {tokenName(item)}
                </button>
              </td>
              <td data-label="Signale">
                <Link href={signalsHref({ q: item.mint })}>
                  {num(item.signals)}
                </Link>
                <small>{num(item.qualified)} qualifiziert</small>
              </td>
              <td data-label="Strategien">
                <Marks by={item.strategies} />
              </td>
              <td data-label="Höchster Score" className="ck-num">
                {decimal(item.best_score)}
              </td>
              <td data-label="Wallets" className="ck-num">
                {num(item.wallets)}
              </td>
              <td data-label="Gruppen" className="ck-num">
                {num(item.groups)}
              </td>
              <td data-label="Liquidität" className="ck-num">
                {item.market ? (
                  <Liquidity row={item.market} />
                ) : (
                  <None why="Markt nicht in der Marktbewertung" />
                )}
              </td>
              <td data-label="Prüfung">
                {item.market ? (
                  <CheckPill value={item.market.check} />
                ) : (
                  <None why="Markt nicht in der Marktbewertung" />
                )}
              </td>
              <td data-label="Neuestes Signal">{dayTime(item.newest_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Marks({ by }: { by: Partial<Record<StrategyId, unknown>> }) {
  return (
    <span className="hb-marks">
      {STRATEGIES.filter((id) => by[id]).map((id) => (
        <span key={id}>
          <StrategyMark id={id} />
          <span className="ck-sr">Strategie {id}</span>
        </span>
      ))}
    </span>
  );
}
