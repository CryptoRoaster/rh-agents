"use client";
import { ArrowDown, ArrowUp } from "lucide-react";
import { signed } from "@/lib/strategy";
import {
  decimal,
  SECURITY,
  since,
  span,
  tokenName,
  type Item,
  type Page,
  type Pipeline,
} from "@/lib/signals";
import { Box, Pager } from "../strategy/parts";
import {
  Amount,
  ColumnMark,
  StateBadge,
  StatusBadge,
  StrategyMark,
  StrategyText,
  WatchButton,
  type Nav,
} from "./parts";

const HEAD: [string | null, string, boolean][] = [
  ["symbol", "Token", false],
  ["strategy", "Strategie", false],
  ["state", "Status", false],
  ["score", "Score", true],
  ["groups", "Gruppen", true],
  ["expected", "Erwartung netto", true],
  ["expected_low", "Untergrenze", true],
  ["signal_at", "Signal vor", true],
  ["valid_until", "Gültigkeit", true],
  ["security", "Sicherheit", false],
];

export function validity(item: Item, now: number): string {
  if (item.valid_until === null) return "–";
  const left = (Date.parse(item.valid_until) - now) / 1_000;
  return left > 0 ? `noch ${span(left)}` : "abgelaufen";
}

export function SignalTable({
  data,
  nav,
  now,
}: {
  data: Page;
  nav: Nav;
  now: number;
}) {
  const sortBy = (key: string) =>
    nav.set({
      sort: key,
      richtung: nav.sort === key && nav.descending ? "auf" : "",
      seite: "",
    });
  return (
    <Box
      title="Signale"
      aside={<span className="sr-muted">{data.total} Treffer</span>}
    >
      {data.items.length === 0 ? (
        <div className="sr-empty">
          {data.total === 0 ? (
            "Kein Signal passt zu dieser Auswahl."
          ) : (
            <>
              Diese Seite gibt es in der Auswahl nicht mehr.{" "}
              <button
                type="button"
                className="sr-link"
                onClick={() => nav.set({ seite: "" })}
              >
                Zur ersten Seite
              </button>
            </>
          )}
        </div>
      ) : (
        <div className="ck-table-wrap ck-stacked si-table">
          <table>
            <caption className="ck-sr">
              Signale mit Status, Score, Erwartungswert und Sicherheit
            </caption>
            <thead>
              <tr>
                <th scope="col">
                  <span className="ck-sr">Merkliste</span>
                </th>
                {HEAD.map(([key, text, numeric]) => {
                  const on = nav.sort === key;
                  return (
                    <th
                      key={text}
                      scope="col"
                      className={numeric ? "ck-num" : undefined}
                      aria-sort={
                        on
                          ? nav.descending
                            ? "descending"
                            : "ascending"
                          : "none"
                      }
                    >
                      <button
                        type="button"
                        className="si-sort"
                        onClick={() => sortBy(key!)}
                      >
                        {text}
                        {on ? (
                          nav.descending ? (
                            <ArrowDown size={13} aria-hidden="true" />
                          ) : (
                            <ArrowUp size={13} aria-hidden="true" />
                          )
                        ) : null}
                      </button>
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {data.items.map((item) => (
                <tr
                  key={item.key}
                  onClick={() => nav.set({ signal: item.key }, true)}
                >
                  <td data-label="Merkliste">
                    <WatchButton mint={item.mint} name={tokenName(item)} />
                  </td>
                  <td data-label="Token">
                    <button
                      type="button"
                      className="sr-link sr-mono"
                      title={item.mint}
                      aria-label={`Signal ${tokenName(item)} öffnen`}
                      onClick={(event) => {
                        event.stopPropagation();
                        nav.set({ signal: item.key }, true);
                      }}
                    >
                      {tokenName(item)}
                    </button>
                  </td>
                  <td data-label="Strategie">
                    <StrategyText id={item.strategy} />
                  </td>
                  <td data-label="Status">
                    <StateBadge column={item.column} text={item.state_name} />
                  </td>
                  <td data-label="Score" className="ck-num">
                    {decimal(item.score)} / {item.possible ?? "–"}
                  </td>
                  <td data-label="Gruppen" className="ck-num">
                    {item.groups ?? "–"}
                  </td>
                  <td data-label="Erwartung netto" className="ck-num">
                    <Amount value={item.expected} />
                  </td>
                  <td data-label="Untergrenze" className="ck-num">
                    {signed(item.expected_low, 4)}
                  </td>
                  <td data-label="Signal vor" className="ck-num">
                    {since(item.signal_at, now)}
                  </td>
                  <td data-label="Gültigkeit" className="ck-num">
                    {validity(item, now)}
                  </td>
                  <td data-label="Sicherheit">
                    <StatusBadge
                      status={item.security}
                      text={SECURITY[item.security] ?? item.security}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <Pager
        offset={data.offset}
        limit={data.limit}
        total={data.total}
        onChange={(offset) => {
          const page = Math.floor(offset / data.limit) + 1;
          nav.set({ seite: page > 1 ? String(page) : "" });
        }}
      />
      <p className="sr-muted">
        Erwartungswert: mittleres Nettoergebnis früherer Fälle derselben
        Strategie in SOL bei 0,10 SOL Einsatz. „–“ heißt nicht bekannt oder für
        diese Strategie nicht verwendet, nie null.
      </p>
    </Box>
  );
}

export function PipelineView({
  data,
  nav,
  now,
}: {
  data: Pipeline;
  nav: Nav;
  now: number;
}) {
  return (
    <Box
      title="Signal-Pipeline"
      aside={
        <span className="sr-muted">
          Jedes Signal steht genau einmal in seinem aktuellen Zustand
        </span>
      }
    >
      <div className="si-pipeline">
        {data.columns.map((column) => (
          <section
            key={column.key}
            aria-label={column.name}
            data-column={column.key}
          >
            <header>
              <ColumnMark id={column.key} />
              <h3>{column.name}</h3>
              <b>{column.total}</b>
            </header>
            <small>{column.states.join(" · ")}</small>
            {column.items.length === 0 ? (
              <p className="si-none">Kein Signal in diesem Zustand.</p>
            ) : (
              <ul>
                {column.items.map((item) => (
                  <li key={item.key}>
                    <button
                      type="button"
                      className="si-card"
                      onClick={() => nav.set({ signal: item.key }, true)}
                    >
                      <span className="si-card-head">
                        <StrategyMark id={item.strategy} />
                        <b className="sr-mono">{tokenName(item)}</b>
                        <span>{decimal(item.score, 0)}</span>
                      </span>
                      <span>{item.state_name}</span>
                      <span className="sr-muted">
                        vor {since(item.signal_at, now)}
                      </span>
                      <span className="si-card-reason">{item.reason_text}</span>
                      {item.failed.length > 0 ? (
                        <span className="sr-muted">
                          Nicht belegt oder nicht bestanden:{" "}
                          {item.failed.slice(0, 3).join(", ")}
                          {item.failed.length > 3
                            ? ` +${item.failed.length - 3}`
                            : ""}
                        </span>
                      ) : null}
                    </button>
                  </li>
                ))}
              </ul>
            )}
            {column.hidden > 0 ? (
              <button
                type="button"
                className="sr-link"
                onClick={() =>
                  nav.set({ ansicht: "", column: column.key }, true)
                }
              >
                {column.hidden} weitere in der Tabelle
              </button>
            ) : null}
          </section>
        ))}
      </div>
      <p className="sr-muted">
        Karten lassen sich nicht verschieben: Der Zustand folgt nur aus den
        Belegen. Den Verlauf der Zustände zeigt das Signaldetail. „Offen“
        enthält auch Positionen mit ungeklärtem Ausstieg.
      </p>
    </Box>
  );
}
