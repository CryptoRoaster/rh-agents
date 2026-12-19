"use client";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { clock, duration, num, when } from "@/lib/cockpit";
import {
  PILOT_PARAM,
  RULES,
  RULE_HINT,
  allPositions,
  approvalText,
  chosenPilot,
  counts,
  equitySeries,
  hold,
  isBook,
  midPrice,
  phaseText,
  pilotPath,
  ratio,
  shortMint,
  sol,
  tone,
  word,
  type Activity,
  type AnyBook,
  type Book,
  type LiveState,
  type PaperCatalog,
  type PilotSummary,
  type PilotView,
  type Position,
  type Rule,
} from "@/lib/paper-trading";
import { untrustedText } from "@/lib/solana";
import { usePoll } from "../../use-poll";
import { useCockpit } from "../shell";
import {
  Details,
  Empty,
  Facts,
  Figure,
  Figures,
  Panel,
  Read,
  Table,
  Tag,
} from "../ui";

const COLOR: Record<Rule, string> = {
  AGENTS: "#1d5fd6",
  FLOW_MOMENTUM: "#6a35b0",
  FIRST_SECURE_INSTANT: "#8a4d00",
};

// Paper Trading: the stream paper pilots' virtual books, one pilot at a time.
// Read from the pilots' own run directories through the read-only API; the
// page starts nothing and asks no provider. A running pilot is re-read every
// 5 s from its own interim state (the runner writes it every 5 s); nothing
// between two reads is made up.
export function PaperTradingArea() {
  const { version } = useCockpit();
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const catalog = usePoll<PaperCatalog>("paper-trading", 60_000, version);
  const ready = catalog.state === "ready" ? catalog.data : null;
  const id = chosenPilot(params.get(PILOT_PARAM), ready);
  const running = ready?.running.includes(id ?? "") ?? false;
  const pilot = usePoll<PilotView>(
    pilotPath(id),
    running ? 5_000 : null,
    version,
  );
  const choose = (next: string) => {
    const query = new URLSearchParams(params.toString());
    query.set(PILOT_PARAM, next);
    router.replace(`${pathname}?${query}`);
  };
  return (
    <>
      <div className="ck-banner" data-tone="warn" role="note">
        <strong>Paper – virtuelles Depot.</strong>
        <span>
          Keine Order, kein Fill auf einer Chain, keine Wallet; die Ausführung
          bleibt gesperrt (trade_release NOT_GRANTED). Eine kleine Stichprobe
          belegt keine dauerhafte Profitabilität.
        </span>
      </div>
      <Read polled={catalog} what="Paper-Piloten">
        {(data) =>
          data.pilots.length === 0 ? (
            <Empty>
              <strong>Keine Paper-Piloten gefunden.</strong>{" "}
              {data.root_found
                ? "Im Pilotverzeichnis liegt noch kein Lauf."
                : "Das Pilotverzeichnis ist auf diesem Rechner nicht vorhanden."}
            </Empty>
          ) : (
            <History catalog={data} current={id} onChoose={choose} />
          )
        }
      </Read>
      {id === null ? null : (
        <Read polled={pilot} what={`Pilot ${id}`}>
          {(data) => <PilotDetail view={data} />}
        </Read>
      )}
    </>
  );
}

function pilotName(number: number) {
  return `PILOT${String(number).padStart(2, "0")}`;
}

function PhaseTag({ phase }: { phase: PilotSummary["phase"] }) {
  const evidence =
    phase === "COMPLETED"
      ? "measured"
      : phase === "RUNNING"
        ? "context"
        : phase === "PREPARED"
          ? "pending"
          : "missing";
  return <Tag evidence={evidence}>{phaseText(phase)}</Tag>;
}

function History({
  catalog,
  current,
  onChoose,
}: {
  catalog: PaperCatalog;
  current: string | null;
  onChoose: (id: string) => void;
}) {
  return (
    <Panel
      title="Pilot-Historie"
      id="historie"
      aside={
        <label className="ck-field">
          Pilot
          <select
            className="ck-run"
            value={current ?? ""}
            onChange={(event) => onChoose(event.target.value)}
          >
            {catalog.pilots.map((item) => (
              <option key={item.id} value={item.id}>
                {pilotName(item.number)} · {phaseText(item.phase)}
              </option>
            ))}
          </select>
        </label>
      }
    >
      <p className="ck-note">
        Jeder Pilot hat eigene Bücher; Werte verschiedener Piloten werden nie
        zusammengezählt.{" "}
        {catalog.latest_completed
          ? `Jüngster abgeschlossener Lauf: ${pilotName(
              catalog.pilots.find((p) => p.id === catalog.latest_completed)
                ?.number ?? 0,
            )}.`
          : "Noch kein abgeschlossener Lauf."}{" "}
        {catalog.open_approvals.length === 0
          ? "Keine Pilot-Freigabe ist offen."
          : `Offene Freigabe: ${catalog.open_approvals.map((a) => untrustedText(a)).join(", ")}.`}
      </p>
      <Table
        caption="Paper-Piloten, neuester zuerst"
        head={[
          { text: "Pilot" },
          { text: "Status" },
          { text: "Beginn" },
          { text: "Laufende" },
          ...RULES.map((rule) => ({ text: rule, numeric: true })),
        ]}
      >
        {catalog.pilots.map((item) => (
          <tr
            key={item.id}
            aria-current={item.id === current ? "true" : undefined}
          >
            <th scope="row">
              <Link href={`/solana/paper-trading?${PILOT_PARAM}=${item.id}`}>
                {pilotName(item.number)}
              </Link>
            </th>
            <td>
              <PhaseTag phase={item.phase} />
            </td>
            <td>{when(item.started_at)}</td>
            <td>{word(item.stream_end)}</td>
            {RULES.map((rule) => {
              const book = item.books.find((b) => b.rule === rule);
              return (
                <td key={rule} className="ck-num">
                  {!book || !book.available ? (
                    "–"
                  ) : (
                    <>
                      {num(book.closed_trades)} abgeschl.
                      {book.unresolved_positions
                        ? ` · ${num(book.unresolved_positions)} ungelöst`
                        : ""}
                      <br />
                      <span data-tone={tone(book.pnl_after_all_costs_lamports)}>
                        {book.closed_trades
                          ? sol(book.pnl_after_all_costs_lamports, {
                              sign: true,
                            })
                          : "kein Ergebnis"}
                      </span>
                    </>
                  )}
                </td>
              );
            })}
          </tr>
        ))}
      </Table>
    </Panel>
  );
}

function PilotDetail({ view }: { view: PilotView }) {
  const books = view.books;
  const ready = books.filter(isBook);
  return (
    <>
      <StatusPanel view={view} />
      <Panel
        title={`Strategiebücher · ${pilotName(view.number)}${view.live ? " · vorläufig" : ""}`}
        id="buecher"
      >
        <p className="ck-note">
          Drei getrennte virtuelle Bücher auf denselben Kurvenzuständen, je{" "}
          {sol(view.terms.virtual_capital_lamports)} Startkapital und{" "}
          {sol(view.terms.entry_lamports)} je Einstieg. Gewinnziel{" "}
          {ratio(view.terms.take_profit, { sign: true })}, Verlustgrenze{" "}
          {ratio(view.terms.stop_loss)}, höchstens{" "}
          {duration(view.terms.max_hold_seconds)} Haltedauer.
        </p>
        <div className="ck-cols ck-books">
          {books.map((book) => (
            <BookCard key={book.rule} book={book} />
          ))}
        </div>
      </Panel>
      {ready.length ? <EquityPanel books={ready} view={view} /> : null}
      {ready.length ? <Comparison books={ready} /> : null}
      <Positions books={books} />
      {view.no_trade_causes.length ? <NoTrade view={view} /> : null}
      {view.activity ? (
        <ActivityPanel activity={view.activity} />
      ) : (
        <Panel title="Bot-Aktivität" id="aktivitaet">
          <Empty>
            <strong>Noch keine Laufzahlen.</strong> Kandidaten, Verfolgungen und
            Ressourcen schreibt der Lauf erst mit seinem Ergebnis; es werden
            keine Zwischenwerte erfunden.
          </Empty>
        </Panel>
      )}
      <SourcePanel view={view} />
    </>
  );
}

// A running pilot's interim state: how old it is, that it is provisional, and
// what only the end of the run can show.
function LiveNote({ live }: { live: LiveState }) {
  const unreadable = live.problem !== null;
  return (
    <div
      className="ck-banner"
      data-tone={unreadable || live.stale ? "warn" : "info"}
      role="status"
      aria-label="Zwischenstand"
    >
      <strong>
        {unreadable
          ? "Zwischenstand nicht lesbar."
          : live.stale
            ? "Zwischenstand veraltet."
            : live.phase === "ENDED"
              ? "Stream beendet – Ergebnis und Auswertung folgen."
              : "Vorläufiger Zwischenstand."}
      </strong>{" "}
      {unreadable ? (
        <>Grund: {word(live.problem)}. Es werden keine Ersatzwerte gezeigt.</>
      ) : (
        <>
          Stand {clock(live.as_of)}
          {typeof live.age_seconds === "number"
            ? ` (vor ${Math.round(live.age_seconds)} s geschrieben)`
            : ""}
          , {num(live.rows ?? 0)} Journalzeilen, alle{" "}
          {num(live.interval_seconds ?? 0)} s aktualisiert. Nur Evidenz bis zu
          diesem Zeitpunkt; erst nach Laufende: Replay-Prüfung, Studie und
          Abgleich der Bücher.
          {live.counters === "NOT_RECORDED_BEFORE_THE_END"
            ? " Ressourcenzähler sind in dieser Wiedergabe erst am Ende aufgezeichnet."
            : ""}
        </>
      )}
    </div>
  );
}

function StatusPanel({ view }: { view: PilotView }) {
  const status = view.status;
  const progress = status.progress;
  return (
    <Panel
      title={`Bot-Status · ${pilotName(view.number)}`}
      id="status"
      aside={<PhaseTag phase={status.phase} />}
    >
      {progress ? (
        <div className="ck-progress" role="group" aria-label="Fortschritt">
          <div
            className="ck-meter"
            role="progressbar"
            aria-label="Laufzeit-Fortschritt"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round((progress.fraction ?? 0) * 100)}
          >
            <span style={{ width: `${(progress.fraction ?? 0) * 100}%` }} />
          </div>
          <p className="ck-note">
            {duration(progress.elapsed_seconds)} von{" "}
            {duration(progress.planned_seconds)} beobachtet, noch{" "}
            {duration(progress.remaining_seconds)} bis{" "}
            {clock(progress.observation_end_at)}.
            {view.live
              ? " Kandidaten, Entscheidungen und Trades: vorläufiger Zwischenstand des Runners."
              : " Zahlen zu Kandidaten und Trades schreibt dieser Lauf erst an seinem Ende."}
          </p>
        </div>
      ) : null}
      {view.live ? <LiveNote live={view.live} /> : null}
      <Facts
        items={[
          ["Runner", phaseText(status.phase)],
          [
            "Freigabe",
            `${untrustedText(status.approval_id ?? "unbekannt")} · ${approvalText(status.approval)}${
              status.approval_state_after
                ? ` (nach dem Lauf: ${untrustedText(status.approval_state_after)})`
                : ""
            }`,
          ],
          ["Beginn", when(status.started_at)],
          ["Ende", when(status.ended_at)],
          ["Laufzeit", duration(status.duration_seconds)],
          ["Laufende", word(status.stream_end)],
          [
            "Watchdog",
            status.watchdog
              ? `${untrustedText(status.watchdog.event)} · ${when(status.watchdog.at)}`
              : "keine Meldung",
          ],
          ["Letzter Datenstand", when(view.last_data_at)],
          ["Gelesen", when(view.read_at)],
        ]}
      />
      {view.warnings.length ? (
        <div className="ck-banner" data-tone="warn" role="status">
          <strong>Hinweise zu den Daten.</strong>
          <ul className="ck-plain-list">
            {view.warnings.map((code) => (
              <li key={code}>{word(code)}</li>
            ))}
          </ul>
        </div>
      ) : null}
    </Panel>
  );
}

function BookCard({ book }: { book: AnyBook }) {
  if (!isBook(book))
    return (
      <section className="ck-book" aria-label={`Buch ${book.rule}`}>
        <h3>{book.rule}</h3>
        <p className="ck-note">{word(book.reason)}</p>
      </section>
    );
  const costs = book.costs_lamports;
  const closed = book.closed_trades > 0;
  return (
    <section
      className="ck-book"
      aria-label={`Buch ${book.rule}`}
      style={{ borderTopColor: COLOR[book.rule] }}
    >
      <h3>{book.rule}</h3>
      <p className="ck-note">{RULE_HINT[book.rule]}</p>
      <Figures>
        <Figure
          value={
            <span data-tone={tone(book.pnl_after_all_costs_lamports)}>
              {closed
                ? sol(book.pnl_after_all_costs_lamports, { sign: true })
                : "–"}
            </span>
          }
          label="Netto nach allen Kosten"
          evidence={closed ? "measured" : "missing"}
          hint={
            closed
              ? `${num(book.closed_trades)} ${book.closed_trades === 1 ? "abgeschlossener Trade" : "abgeschlossene Trades"}`
              : "kein abgeschlossener Trade"
          }
        />
      </Figures>
      <Facts
        items={[
          ["Startkapital", sol(book.capital_lamports)],
          [
            "Portfoliowert",
            book.portfolio_value_lamports === null
              ? word(book.portfolio_basis)
              : sol(book.portfolio_value_lamports),
          ],
          [
            "Realisiert",
            closed ? sol(book.realized_pnl_lamports, { sign: true }) : "–",
          ],
          [
            "Unrealisiert",
            book.unrealized_pnl_lamports === null
              ? word(book.unrealized_basis)
              : sol(book.unrealized_pnl_lamports),
          ],
          [
            "Brutto vor Kosten",
            closed ? sol(book.pnl_before_costs_lamports, { sign: true }) : "–",
          ],
          [
            "Trades",
            `${num(book.closed_trades)} abgeschlossen · ${num(book.unresolved_positions)} ungelöst`,
          ],
          ["Trefferquote", closed ? ratio(book.hit_rate) : "nicht messbar"],
          [
            "Max. Drawdown",
            closed ? sol(book.max_drawdown_lamports) : "nicht messbar",
          ],
          [
            "Kurvengebühren und Preisimpact",
            costs && closed ? sol(costs.curve_fees_and_impact) : "–",
          ],
          [
            "Slippage-Abschlag, Netzwerk, Rent",
            costs && closed ? sol(costs.haircut_network_and_rent) : "–",
          ],
          [
            "Haltedauer",
            book.mean_hold_seconds === null
              ? "–"
              : `Ø ${hold(book.mean_hold_seconds)}`,
          ],
        ]}
      />
      {book.unresolved_positions ? (
        <p className="ck-note" data-evidence="missing">
          {num(book.unresolved_positions)} Position ohne belegten Exit: Verkauf,
          Ergebnis und Wert sind nicht belegt und werden nicht geschätzt.
        </p>
      ) : null}
    </section>
  );
}

function EquityPanel({ books, view }: { books: Book[]; view: PilotView }) {
  const series = books.map((book) => ({ book, data: equitySeries(book) }));
  const all = series.flatMap((s) => s.data.map((p) => p.sol));
  const low = Math.min(...all);
  const high = Math.max(...all);
  const pad = Math.max((high - low) * 0.2, 0.005);
  return (
    <Panel title="Equity-Kurve" id="equity">
      <p className="ck-note">
        Realisiertes Kapital je Buch: Startkapital, dann jeder belegte Exit nach
        allen Kosten. Zwischen zwei belegten Zeitpunkten wird kein Kurs
        angenommen; eine Position ohne belegten Exit hat keinen Wert.
      </p>
      <div
        className="ck-equity"
        role="img"
        aria-label={`Realisiertes Kapital je Strategiebuch, ${pilotName(view.number)}`}
      >
        <ResponsiveContainer
          width="100%"
          height="100%"
          minWidth={0}
          initialDimension={{ width: 700, height: 260 }}
        >
          <LineChart margin={{ top: 12, right: 20, bottom: 4, left: 8 }}>
            <CartesianGrid stroke="var(--ck-line-soft)" />
            <XAxis
              dataKey="t"
              type="number"
              scale="time"
              domain={["dataMin", "dataMax"]}
              tickFormatter={(t: number) => clock(new Date(t).toISOString())}
              tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
              allowDuplicatedCategory={false}
            />
            <YAxis
              domain={[low - pad, high + pad]}
              tickFormatter={(v: number) => `${v.toFixed(3)}`}
              width={56}
              tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
              label={{
                value: "SOL",
                angle: -90,
                position: "insideLeft",
                fill: "var(--ck-muted)",
                fontSize: 12,
              }}
            />
            <Tooltip
              labelFormatter={(t) => when(new Date(Number(t)).toISOString())}
              formatter={(v, name) => [`${Number(v).toFixed(4)} SOL`, name]}
              contentStyle={{ fontSize: 12 }}
            />
            <Legend wrapperStyle={{ fontSize: 13 }} />
            {series.map(({ book, data }) => (
              <Line
                key={book.rule}
                data={data}
                dataKey="sol"
                name={book.rule}
                type="stepAfter"
                stroke={COLOR[book.rule]}
                strokeWidth={2}
                dot={{ r: 3 }}
                isAnimationActive={false}
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </div>
      <ul className="ck-plain-list">
        {books.map((book) => (
          <li key={book.rule}>
            <strong style={{ color: COLOR[book.rule] }}>{book.rule}:</strong>{" "}
            {book.equity.points
              .map((p) => `${clock(p.at)} ${sol(p.lamports)}`)
              .join(" → ")}
            {book.equity.unresolved_from
              ? ` · ab ${clock(book.equity.unresolved_from)} offene Position ohne belegten Exit, kein Portfoliowert`
              : ""}
          </li>
        ))}
      </ul>
    </Panel>
  );
}

function Comparison({ books }: { books: Book[] }) {
  return (
    <Panel title="Strategievergleich" id="vergleich">
      <Table
        caption="Strategiebücher im Vergleich"
        head={[
          { text: "Buch" },
          { text: "Trades", numeric: true },
          { text: "Netto-PnL", numeric: true },
          { text: "Trefferquote", numeric: true },
          { text: "Max. Drawdown", numeric: true },
          { text: "Kosten", numeric: true },
          { text: "Haltedauer", numeric: true },
        ]}
      >
        {books.map((book) => {
          const closed = book.closed_trades > 0;
          const costs = book.costs_lamports;
          return (
            <tr key={book.rule}>
              <th scope="row">{book.rule}</th>
              <td className="ck-num">
                {num(book.closed_trades)} / {num(book.entries)}
                {book.unresolved_positions
                  ? ` (${num(book.unresolved_positions)} ungelöst)`
                  : ""}
              </td>
              <td className="ck-num">
                <span data-tone={tone(book.pnl_after_all_costs_lamports)}>
                  {closed
                    ? sol(book.pnl_after_all_costs_lamports, { sign: true })
                    : "–"}
                </span>
              </td>
              <td className="ck-num">{closed ? ratio(book.hit_rate) : "–"}</td>
              <td className="ck-num">
                {closed ? sol(book.max_drawdown_lamports) : "–"}
              </td>
              <td className="ck-num">
                {closed && costs
                  ? sol(
                      costs.curve_fees_and_impact +
                        costs.haircut_network_and_rent,
                    )
                  : "–"}
              </td>
              <td className="ck-num">
                {book.mean_hold_seconds === null
                  ? "–"
                  : hold(book.mean_hold_seconds)}
              </td>
            </tr>
          );
        })}
      </Table>
      <p className="ck-note">
        Trades: abgeschlossen / Einstiege. Mit{" "}
        {num(Math.max(...books.map((b) => b.closed_trades)))} abgeschlossenen
        Trade(s) je Buch ist keine Aussage über nachhaltige Profitabilität
        möglich; der Vergleich zeigt nur, was in diesem einen Lauf geschah.
      </p>
    </Panel>
  );
}

function Positions({ books }: { books: AnyBook[] }) {
  const positions = allPositions(books);
  const withheld = books
    .filter(isBook)
    .filter((book) => book.positions === null);
  return (
    <Panel title="Positionen und Trade-Historie" id="positionen">
      {withheld.map((book) => (
        <div
          key={book.rule}
          className="ck-banner"
          data-tone="warn"
          role="status"
        >
          <strong>{book.rule}: Einzelpositionen nicht angezeigt.</strong>
          <span>
            {word(book.positions_reason)}. Die Summen des Buchs stammen aus der
            gespeicherten Studie.
          </span>
        </div>
      ))}
      {positions.length === 0 ? (
        <Empty>
          <strong>Keine Position.</strong> In diesem Lauf kam in keinem Buch ein
          Einstieg zustande.
        </Empty>
      ) : (
        <>
          <Table
            caption="Positionen aller Strategiebücher, nach Einstieg"
            head={[
              { text: "Token" },
              { text: "Buch" },
              { text: "Status" },
              { text: "Einstieg (Fill)" },
              { text: "Kaufkurs (Mid)", numeric: true },
              { text: "Größe", numeric: true },
              { text: "Exit (Fill)" },
              { text: "Verkaufskurs (Mid)", numeric: true },
              { text: "Haltedauer", numeric: true },
              { text: "Brutto", numeric: true },
              { text: "Netto", numeric: true },
            ]}
          >
            {positions.map((p) => (
              <PositionRow key={`${p.rule}-${p.entry.fill_at}`} position={p} />
            ))}
          </Table>
          <p className="ck-note">
            Kurse: Grenzpreis der Bonding-Kurve in Lamports je Roh-Einheit des
            Tokens, wie aufgezeichnet. Brutto: Kursänderung ohne Kosten; Netto:
            nach Kurvengebühren, Preisimpact, Slippage-Abschlag,
            Netzwerkgebühren und Rent.
          </p>
          {positions.map((p) => (
            <PositionDetails
              key={`d-${p.rule}-${p.entry.fill_at}`}
              position={p}
            />
          ))}
        </>
      )}
    </Panel>
  );
}

function PositionRow({ position: p }: { position: Position }) {
  const closed = p.status === "CLOSED";
  return (
    <tr data-status={p.status}>
      <th scope="row">
        <span className="ck-mono" title={p.mint ?? undefined}>
          {shortMint(p.mint)}
        </span>
      </th>
      <td>{p.rule}</td>
      <td>
        {closed ? (
          <Tag evidence="measured">Geschlossen</Tag>
        ) : p.status === "OPEN" ? (
          <Tag evidence="pending">Offen – Exit ausstehend</Tag>
        ) : (
          <Tag evidence="missing">Ungelöst</Tag>
        )}
      </td>
      <td>{when(p.entry.fill_at)}</td>
      <td className="ck-num">{midPrice(p.entry.mid_lamports_per_raw_token)}</td>
      <td className="ck-num">{sol(p.entry.lamports_in)}</td>
      <td>{closed ? when(p.exit?.fill_at) : "kein belegter Exit"}</td>
      <td className="ck-num">
        {closed ? midPrice(p.exit?.mid_lamports_per_raw_token) : "nicht belegt"}
      </td>
      <td className="ck-num">
        {closed ? hold(p.exit?.hold_seconds) : "nicht belegt"}
      </td>
      <td className="ck-num">
        {p.result
          ? sol(p.result.pnl_before_costs_lamports, { sign: true })
          : "–"}
      </td>
      <td className="ck-num">
        <span data-tone={tone(p.result?.pnl_after_all_costs_lamports)}>
          {p.result
            ? sol(p.result.pnl_after_all_costs_lamports, { sign: true })
            : "nicht belegt"}
        </span>
      </td>
    </tr>
  );
}

function PositionDetails({ position: p }: { position: Position }) {
  const agents = p.agents_at_entry;
  return (
    <Details
      summary={`${p.rule} · ${shortMint(p.mint)} · Einstieg ${clock(p.entry.fill_at)}: Begründung, Kosten, Agenten, Sicherheit`}
    >
      <Facts
        items={[
          [
            "Token (Mint)",
            <span key="m" className="ck-mono">
              {untrustedText(p.mint ?? "unbekannt")}
            </span>,
          ],
          ["Verfolgung", num(p.follow)],
          ["Entscheidung (Einstieg)", when(p.entry.decision_at)],
          ["Fill (Einstieg)", when(p.entry.fill_at)],
          ["Positionsgröße", sol(p.entry.lamports_in)],
          ["Token (mindestens)", num(p.entry.tokens_minimum)],
          ["Entry-Begründung", RULE_HINT[p.rule]],
          [
            "Exit-Begründung",
            p.exit ? word(p.exit.reason) : word(p.unresolved?.reason),
          ],
          ...(p.exit
            ? ([
                ["Entscheidung (Exit)", when(p.exit.decision_at)],
                [
                  "Kursänderung (Mid)",
                  ratio(p.exit.return_mid, { sign: true }),
                ],
                [
                  "Erlös erwartet / mindestens",
                  `${sol(p.exit.sell_expected_lamports)} / ${sol(p.exit.sell_minimum_lamports)}`,
                ],
                ["Liquidität beim Exit", sol(p.exit.exit_real_sol_lamports)],
              ] as [string, string][])
            : ([
                [
                  "Letzter quotierter Zustand",
                  when(p.unresolved?.last_quoted_state_at),
                ],
              ] as [string, string][])),
          ...(p.costs
            ? ([
                [
                  "Kurvengebühren und Preisimpact",
                  sol(p.costs.curve_fees_and_impact_lamports),
                ],
                [
                  "Slippage-Abschlag (beide Seiten)",
                  p.costs.haircut_lamports === undefined
                    ? "nicht getrennt belegt"
                    : sol(p.costs.haircut_lamports),
                ],
                [
                  "Netzwerkgebühren",
                  p.costs.network_fees_lamports === undefined
                    ? "nicht getrennt belegt"
                    : sol(p.costs.network_fees_lamports),
                ],
                [
                  "Rent (Token-Konto)",
                  p.costs.rent_lamports === undefined
                    ? "nicht getrennt belegt"
                    : sol(p.costs.rent_lamports),
                ],
                ["Kosten gesamt", sol(p.costs.total_lamports)],
              ] as [string, string][])
            : ([["Kosten", "ohne belegten Exit nicht bestimmbar"]] as [
                string,
                string,
              ][])),
          [
            "Agenten beim Einstieg",
            agents
              ? `VECTOR ${untrustedText(agents.vector)} · PULSE ${untrustedText(agents.pulse)} · COMMANDER ${untrustedText(agents.commander_operational)} (Paper: ${untrustedText(agents.commander_paper)})`
              : "nicht aufgezeichnet",
          ],
          [
            "Sicherheit",
            p.security.verified_at_entry
              ? `beim Einstieg erfüllt: ${p.security.conditions.map(word).join(", ")}`
              : "nicht erfüllt",
          ],
          [
            "SENTINEL (Live-Ausführung)",
            p.sentinel_at_entry && p.sentinel_at_entry.length
              ? `gesperrt: ${p.sentinel_at_entry.map((c) => untrustedText(c)).join(", ")}`
              : "keine Angabe",
          ],
        ]}
      />
    </Details>
  );
}

function NoTrade({ view }: { view: PilotView }) {
  return (
    <Panel title="Warum kein Trade" id="ursachen">
      <ol className="ck-plain-list">
        {view.no_trade_causes.map((cause, index) => (
          <li key={`${cause.code}-${index}`}>
            <strong>{word(cause.code)}</strong>
            <CauseDetail detail={cause.detail} />
          </li>
        ))}
      </ol>
    </Panel>
  );
}

function CauseDetail({ detail }: { detail: unknown }) {
  if (!detail || typeof detail !== "object") return null;
  const item = detail as Record<string, unknown>;
  if ("refusals" in item) {
    const refusals = item.refusals as Record<string, number>;
    return (
      <span className="ck-note">
        {" "}
        – {untrustedText(item.rule)}:{" "}
        {counts(refusals)
          .map(([code, n]) => `${word(code)} ${num(n)}×`)
          .join(", ")}
      </span>
    );
  }
  if ("join" in item)
    return (
      <span className="ck-note">
        {" "}
        – Verfolgung {num(item.follow as number)}: Join{" "}
        {word(item.join as string)}, Abdeckung {word(item.coverage as string)},{" "}
        {num(item.trades as number)} Trades
      </span>
    );
  if ("states" in item) {
    const states = item.states as Record<string, number>;
    return (
      <span className="ck-note">
        {" "}
        – Pool {num(item.pool as number)}:{" "}
        {counts(states)
          .map(([code, n]) => `${word(code)} ${num(n)}`)
          .join(", ")}
      </span>
    );
  }
  return null;
}

function Meter({
  label: text,
  used,
  limit,
  unit,
}: {
  label: string;
  used: number | null;
  limit: number | null;
  unit?: string;
}) {
  const share = used !== null && limit ? Math.min(1, used / limit) : 0;
  return (
    <div className="ck-limit">
      <div className="ck-limit-head">
        <span>{text}</span>
        <strong>
          {num(used)}
          {limit ? ` von ${num(limit)}` : ""}
          {unit ? ` ${unit}` : ""}
        </strong>
      </div>
      <div
        className="ck-meter"
        role="meter"
        aria-label={text}
        aria-valuemin={0}
        aria-valuemax={limit ?? 0}
        aria-valuenow={used ?? 0}
      >
        <span style={{ width: `${share * 100}%` }} />
      </div>
    </div>
  );
}

function ActivityPanel({ activity }: { activity: Activity }) {
  const candidates = activity.candidates;
  const discovery = activity.discovery;
  const resources = activity.resources;
  const security = activity.security;
  const agents = activity.agents;
  return (
    <Panel title="Bot-Aktivität" id="aktivitaet">
      <Figures>
        <Figure
          value={num(candidates?.pool ?? activity.selection?.pool ?? null)}
          label="Kandidaten im Pool"
          evidence="measured"
          hint={`${num(discovery.new_curves ?? null)} neue Kurven entdeckt`}
        />
        <Figure
          value={num(candidates?.screened_curves ?? null)}
          label="Geprüfte Kurven"
          evidence={candidates ? "measured" : "missing"}
          hint={
            candidates
              ? `${num(candidates.screens)} Prüfrunden, ${num(candidates.passed_screen)} bestanden`
              : "in dieser Auswertung nicht erfasst"
          }
        />
        <Figure
          value={num(activity.follows.length)}
          label="Beobachtete Kurven"
          evidence="measured"
        />
        <Figure
          value={num(activity.eligible_instants)}
          label="Zulässige Entscheidungszeitpunkte"
          evidence="measured"
          hint={
            activity.decisions === null
              ? undefined
              : `${num(activity.decisions)} Agenten-Entscheidungen`
          }
        />
      </Figures>
      <div className="ck-cols">
        <section>
          <h3>Beobachtete Token</h3>
          {activity.follows.length === 0 ? (
            <p className="ck-note">Keine Kurve wurde verfolgt.</p>
          ) : (
            <Table
              caption="Verfolgte Kurven"
              head={[
                { text: "Nr." },
                { text: "Token" },
                { text: "Trades", numeric: true },
                { text: "Abdeckung" },
                { text: "Ende" },
              ]}
            >
              {activity.follows.map((f) => (
                <tr key={`${f.number}`}>
                  <th scope="row">{num(f.number)}</th>
                  <td>
                    <span className="ck-mono" title={f.mint ?? undefined}>
                      {shortMint(f.mint)}
                    </span>
                    {f.mayhem ? " · Mayhem" : ""}
                  </td>
                  <td className="ck-num">{num(f.trades)}</td>
                  <td>
                    {word(f.coverage)} · {word(f.join)}
                  </td>
                  <td>{word(f.release_reason)}</td>
                </tr>
              ))}
            </Table>
          )}
        </section>
        <section>
          <h3>Liquidität und Marktaktivität der Kandidaten</h3>
          {activity.chosen.length === 0 ? (
            <p className="ck-note">
              Kein Kandidat kam bis zur Holder-Prüfung; keine Liquidität einzeln
              aufgezeichnet.
            </p>
          ) : (
            <Table
              caption="Kandidaten mit Holder-Prüfung"
              head={[
                { text: "Token" },
                { text: "Liquidität", numeric: true },
                { text: "Zufluss/min", numeric: true },
                { text: "Top-10", numeric: true },
                { text: "Ergebnis" },
              ]}
            >
              {activity.chosen.map((c) => (
                <tr key={`${c.mint}-${c.screened_at}`}>
                  <th scope="row">
                    <span className="ck-mono" title={c.mint ?? undefined}>
                      {shortMint(c.mint)}
                    </span>
                  </th>
                  <td className="ck-num">{sol(c.real_sol_lamports)}</td>
                  <td className="ck-num">
                    {c.inflow_sol_per_minute === null
                      ? "–"
                      : `${Number(c.inflow_sol_per_minute).toLocaleString("de-DE", { maximumFractionDigits: 2 })} SOL`}
                  </td>
                  <td className="ck-num">{ratio(c.top10_share_excl_curve)}</td>
                  <td>{word(c.state)}</td>
                </tr>
              ))}
            </Table>
          )}
        </section>
      </div>
      <div className="ck-cols">
        <section>
          <h3>Ablehnungsgründe</h3>
          <CountList
            title="Letzter Prüfbefund je Kurve"
            value={candidates?.last_refusal_per_curve}
          />
          <CountList
            title="Endzustand der Kandidaten"
            value={candidates?.final_states ?? activity.selection?.states}
          />
        </section>
        <section>
          <h3>Sicherheitsprüfungen und Agentenentscheidungen</h3>
          <Facts
            items={[
              [
                "Sicherheit verifiziert",
                security
                  ? `${num(security.instants.verified ?? 0)} von ${num(security.instants.evaluated ?? 0)} Zeitpunkten`
                  : "nicht ausgewertet",
              ],
              [
                "Fehlende Pflichtevidenz",
                security
                  ? counts(security.required_evidence_missing).length
                    ? counts(security.required_evidence_missing)
                        .map(([c, n]) => `${untrustedText(c)} ${num(n)}`)
                        .join(", ")
                    : "keine"
                  : "–",
              ],
              [
                "VECTOR-Setups / PULSE-Auslöser",
                agents
                  ? `${num(agents.vector_setups)} / ${num(agents.pulse_triggers)}`
                  : "–",
              ],
              [
                "Nutzbare Urteile je Agent",
                agents?.usable
                  ? counts(agents.usable)
                      .map(([role, n]) => `${untrustedText(role)} ${num(n)}`)
                      .join(", ")
                  : "–",
              ],
              [
                "COMMANDER",
                agents?.commander
                  ? counts(agents.commander)
                      .map(([c, n]) => `${untrustedText(c)} ${num(n)}`)
                      .join(", ")
                  : "–",
              ],
              [
                "An die Ausführung weitergegeben",
                agents ? num(agents.executions_forwarded) : "–",
              ],
            ]}
          />
        </section>
      </div>
      <section>
        <h3>Ressourcen und Budgetgrenzen</h3>
        <div className="ck-limits">
          <Meter
            label="Reservierte Credits"
            used={resources.reserved_credits.used}
            limit={resources.reserved_credits.limit}
          />
          <Meter
            label="HTTP-Abfragen"
            used={resources.http_reads.used}
            limit={resources.http_reads.limit}
          />
          <Meter
            label="Stream-Nachrichten"
            used={resources.messages.used}
            limit={resources.messages.limit}
          />
          <Meter
            label="Stream-Bytes"
            used={resources.bytes.used}
            limit={resources.bytes.limit}
          />
          <Meter
            label="Abonnements"
            used={resources.subscriptions.used}
            limit={resources.subscriptions.limit}
          />
        </div>
        <p className="ck-note">
          Geschätzt {num(resources.estimated_credits)} Credits verbraucht
          (Schätzung, keine Abrechnung), {num(resources.trades_received)}{" "}
          Markt-Trades empfangen.
        </p>
      </section>
    </Panel>
  );
}

function CountList({
  title,
  value,
}: {
  title: string;
  value: Record<string, number> | null | undefined;
}) {
  const items = counts(value);
  return (
    <div>
      <p className="ck-note">{title}</p>
      {items.length === 0 ? (
        <p className="ck-note">nicht erfasst</p>
      ) : (
        <ul className="ck-plain-list">
          {items.map(([code, n]) => (
            <li key={code}>
              {word(code)}: <strong>{num(n)}</strong>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function SourcePanel({ view }: { view: PilotView }) {
  return (
    <Panel title="Datenquelle und Prüfungen" id="quelle">
      <Facts
        items={[
          [
            "Auswertung",
            view.study
              ? `${untrustedText(view.study.version)} · ${when(view.study.written_at)}`
              : "keine Studie",
          ],
          [
            "Nachrechnung der Bücher",
            `${word(view.recompute.status)}${
              view.recompute.reason
                ? ` (${untrustedText(view.recompute.reason)})`
                : ""
            }`,
          ],
          [
            "Replay",
            view.replay
              ? view.replay.equivalent
                ? "gleichwertig"
                : "nicht gleichwertig"
              : "nicht geprüft",
          ],
          ["Code-Stand des Laufs", untrustedText(view.code_sha ?? "unbekannt")],
          ["Lauf-ID", untrustedText(view.run_id ?? "unbekannt")],
          [
            "Dateien",
            Object.entries(view.files)
              .map(
                ([name, state]) =>
                  `${untrustedText(name)}: ${untrustedText(state)}`,
              )
              .join(" · "),
          ],
          ["Kennzeichnung", untrustedText(view.label, 120)],
        ]}
      />
    </Panel>
  );
}
