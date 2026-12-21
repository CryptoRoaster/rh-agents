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
  faultText,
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
function eventTrigger(view: SeriesView, state: string): string {
  if (state === "SCANNING" || state === "FOLLOWING")
    return view.trigger?.reason === "OPEN_POSITIONS"
      ? "läuft: offene Position"
      : `läuft: ${num(view.trigger?.count ?? null)} Kandidaten`;
  if (state === "STOPPED" || state === "ERROR" || state === "RECOVERING")
    return "kein Segment";
  if (state === "PAPER_POSITION_OPEN" || (view.open_positions?.positions ?? 0))
    return "sobald Budget frei: offene Position";
  return "bei liquidem Kandidaten";
}

function discoveryText(view: SeriesView): string {
  const d = view.discovery;
  if (!d) return "nicht belegt";
  if (d.live === false && d.state === "DISCOVERY")
    return `nicht live – zuletzt verbunden ${when(d.updated_at)}`;
  if (d.state === "DISCOVERY") return "verbunden";
  if (d.state === "ENDED") return "pausiert (Segment oder Stopp)";
  return d.reason ? `${d.state} · ${d.reason}` : d.state;
}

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
  const event = view.operation === "EVENT";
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
          {(view.chain?.length ?? 0) > 1 ? (
            <span data-series-chain>
              {" "}
              · löst ab {view.chain?.slice(0, -1).join(", ")} (Fenster und
              Bücher fortgeführt)
            </span>
          ) : null}
        </span>
      </PanelHeading>
      <div className="series-facts">
        <div>
          <h3>Status</h3>
          <strong data-series-reason>{reasonText(view.reason)}</strong>
          <small>Letzte Meldung {when(view.updated_at)}</small>
          {view.recovery && state === "RECOVERING" ? (
            <small data-series-recovery>
              Versuch {view.recovery.attempt} / {view.recovery.max_attempts} ·
              heute {view.recovery.today} / {view.recovery.day_limit} · nächste
              Prüfung {when(view.recovery.retry_at)} ·{" "}
              {faultText(view.recovery)}
            </small>
          ) : null}
          {state === "ERROR" && (view.failure || view.crash) ? (
            <small data-series-fault>
              Ursache: {faultText(view.failure ?? view.crash)}
            </small>
          ) : null}
        </div>
        {event ? (
          <div data-series-trigger>
            <h3>Auslöser</h3>
            <strong>{eventTrigger(view, state)}</strong>
            <small>
              keine feste Uhrzeit · max. {series?.max_windows_per_day ?? "–"}{" "}
              Segmente je Tag
            </small>
          </div>
        ) : (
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
        )}
        <div>
          <h3>{event ? "Segmente" : "Fenster"}</h3>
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
              ? `${num(budget.needed)} je ${event ? "Segment" : "Fenster"} nötig · knappste Grenze ${capName(budget.binding)}${
                  budget.reset_at ? ` · frei ab ${when(budget.reset_at)}` : ""
                }`
              : "noch keine Budgetprüfung"}
          </small>
        </div>
      </div>
      {event ? (
        <div className="series-facts" data-series-event>
          <div>
            <h3>Kostenlose Discovery</h3>
            <strong>{discoveryText(view)}</strong>
            <small>
              PumpPortal subscribeNewToken · 0 Credits · heute{" "}
              {num(view.discovery?.usage.claims ?? null)} neue Kurven
            </small>
          </div>
          <div>
            <h3>Offene Paper-Positionen</h3>
            <strong>{num(view.open_positions?.positions ?? null)}</strong>
            <small>
              werden im nächsten Segment weiter beobachtet · kein erfundener
              Exit
            </small>
          </div>
          <div>
            <h3>Credits der Freigabe</h3>
            <strong>
              {num(view.credits?.spent_reserved ?? null)} /{" "}
              {num(view.credits?.ceiling ?? null)}
            </strong>
            <small>reserviert (Obergrenze, tatsächlich ≤)</small>
          </div>
        </div>
      ) : null}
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
