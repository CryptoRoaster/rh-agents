"use client";
import Link from "next/link";
import { usePoll } from "@/components/solana/use-poll";
import { num, when } from "@/lib/cockpit";
import { RULE_TITLE, sol, tone } from "@/lib/paper-trading";
import {
  SERIES_PATH,
  STATE_TEXT,
  STATE_TONE,
  capName,
  hitRate,
  reasonText,
  seriesState,
  type SeriesView,
} from "@/lib/paper-series";
import { PanelHeading, StatusBadge } from "./ui";

// The continuous paper operation (RH-CONTINUOUS-PAPER-TRADING-01): the
// controller's state, the next window, the remaining budget and the books
// summed over the evidenced windows only. A running window is shown apart as
// provisional; an unresolved position is counted, never valued.
export function SeriesPanel() {
  const polled = usePoll<SeriesView>(SERIES_PATH, 15_000, 0);
  if (polled.state === "loading")
    return (
      <section className="panel series-panel" data-source="series">
        <PanelHeading title="Paper-Dauerbetrieb" />
        <p className="solana-panel-state" role="status">
          Lade Dauerbetrieb …
        </p>
      </section>
    );
  if (polled.state === "error")
    return (
      <section className="panel series-panel" data-source="series">
        <PanelHeading title="Paper-Dauerbetrieb" />
        <p className="solana-panel-state" role="status">
          Dauerbetrieb nicht lesbar ({polled.message}). Es werden keine
          Ersatzwerte gezeigt.
        </p>
      </section>
    );
  const view = polled.data;
  const state = seriesState(view);
  if (!state)
    return (
      <section className="panel series-panel" data-source="series">
        <PanelHeading title="Paper-Dauerbetrieb">
          <StatusBadge tone="slate">nicht eingerichtet</StatusBadge>
        </PanelHeading>
        <p className="solana-panel-state" role="status">
          {reasonText(view.reason)}. Einzelpiloten bleiben unten sichtbar.
        </p>
      </section>
    );
  const cumulative = view.cumulative;
  const windows = view.windows ?? [];
  const budget = view.budget;
  const series = view.series;
  return (
    <section
      className="panel series-panel"
      data-source="series"
      data-series-state={state}
    >
      <PanelHeading title="Paper-Dauerbetrieb">
        <StatusBadge tone={STATE_TONE[state]}>{STATE_TEXT[state]}</StatusBadge>
        <span className="subtle-label">
          {view.series_id} · nur Paper · trade_release {view.trade_release}
        </span>
      </PanelHeading>
      <div className="series-facts">
        <div>
          <h3>Status</h3>
          <strong data-series-reason>{reasonText(view.reason)}</strong>
          <small>Letzte Meldung {when(view.updated_at)}</small>
        </div>
        <div>
          <h3>Nächstes Fenster</h3>
          <strong>
            {state === "RUNNING"
              ? "läuft jetzt"
              : state === "STOPPED" || state === "ERROR"
                ? "keines geplant"
                : when(view.next_window_at)}
          </strong>
          <small>
            Slots UTC {(series?.slots_utc ?? []).join(" · ") || "–"} · max.{" "}
            {series?.max_windows_per_day ?? "–"} je Tag
          </small>
        </div>
        <div>
          <h3>Fenster</h3>
          <strong>
            {num(windows.length)} / {num(series?.max_windows ?? null)}
          </strong>
          <small>
            belegt ausgewertet{" "}
            {num(cumulative?.totals.windows_evidenced ?? null)} · Serie bis{" "}
            {when(series?.ends_at)}
          </small>
        </div>
        <div>
          <h3>Restbudget jetzt</h3>
          <strong>
            {budget ? `${num(budget.available)} Credits` : "nicht belegt"}
          </strong>
          <small>
            {budget
              ? `${num(budget.needed)} je Fenster nötig · knappste Grenze ${capName(budget.binding)}${
                  budget.reset_at ? ` · frei ab ${when(budget.reset_at)}` : ""
                }`
              : "noch keine Budgetprüfung"}
          </small>
        </div>
      </div>
      {view.current ? (
        <p className="series-current" role="status">
          Laufendes Fenster{" "}
          <Link href={`/?pilot=${view.current.pilot}`}>
            {view.current.pilot}
          </Link>{" "}
          · Zwischenstand vorläufig, nicht in den kumulierten Büchern.
        </p>
      ) : null}
      <div className="table-scroll">
        <table className="series-books">
          <caption>
            Kumuliert über belegte Fenster (nach allen Kosten; Bücher nie
            addiert)
          </caption>
          <thead>
            <tr>
              <th scope="col">Buch</th>
              <th scope="col">Trades</th>
              <th scope="col">Netto</th>
              <th scope="col">Trefferquote</th>
              <th scope="col">Max. Drawdown</th>
              <th scope="col">Ungelöst</th>
            </tr>
          </thead>
          <tbody>
            {(cumulative?.books ?? []).map((book) => (
              <tr key={book.rule} data-series-book={book.rule}>
                <th scope="row">{RULE_TITLE[book.rule] ?? book.rule}</th>
                <td>
                  {num(book.closed_trades)} / {num(book.entries)}
                </td>
                <td className={tone(book.pnl_after_all_costs_lamports)}>
                  {book.closed_trades || book.entries
                    ? sol(book.pnl_after_all_costs_lamports, { sign: true })
                    : "nicht belegt"}
                </td>
                <td>{hitRate(book.hit_rate)}</td>
                <td>{sol(book.max_drawdown_lamports)}</td>
                <td>
                  {num(book.unresolved_positions)}
                  {book.unresolved_positions ? " (ohne Wert)" : ""}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {windows.length ? (
        <ul className="series-windows" aria-label="Fenster der Serie">
          {windows.slice(0, 6).map((item) => (
            <li key={item.pilot}>
              <Link href={`/solana/paper-trading?pilot=${item.pilot}`}>
                {item.window_id?.slice(-4) ?? "?"} · {item.pilot}
              </Link>{" "}
              · {item.phase}
              {item.outcome ? ` · ${item.outcome}` : ""}
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
