"use client";
import { num } from "@/lib/cockpit";
import { atMost, span, STRATEGY, type StrategyId } from "@/lib/signals";
import { share, shareAtLeast } from "@/lib/strategy";
import {
  dayTime,
  type EvidenceReport,
  type StageRow,
  type WindowSet,
} from "@/lib/intelligence";
import { StrategyMark } from "../signals/parts";

// What the last stored report measured, replayed or simulated. Each block names its own
// class of evidence: a replayed or simulated figure never stands beside a measured one
// without saying so. Nothing here can be changed from the page.

const CLASS: Record<string, [string, string]> = {
  MEASURED: ["gemessen", "ok"],
  PARTIALLY_RECORDED: ["gemessen, unvollständig", "open"],
  REPLAYED: ["nachgespielt", "open"],
  SIMULATED: ["simuliert", "later"],
  ESTIMATED: ["geschätzt", "open"],
};

export function EvidenceClass({ state }: { state: string }) {
  const [text, kind] = CLASS[state] ?? [state, "open"];
  return (
    <span className="si-badge" data-kind={kind}>
      {text}
    </span>
  );
}

const decimal = (value: number | null | undefined, digits = 1) =>
  value === null || value === undefined
    ? "unbekannt"
    : value.toLocaleString("de-DE", { maximumFractionDigits: digits });
const seconds = (value: number | null | undefined) =>
  value === null || value === undefined
    ? "unbekannt"
    : value < 60
      ? `${decimal(value)} s`
      : span(value);

export function Strategy({ id }: { id: StrategyId }) {
  return (
    <span className="si-strategy">
      <StrategyMark id={id} /> <span>{STRATEGY[id].name}</span>
    </span>
  );
}

export function Block({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <details>
      <summary>{title}</summary>
      {children}
    </details>
  );
}

export function Table({
  head,
  rows,
}: {
  head: string[];
  rows: { key: string; cells: React.ReactNode[] }[];
}) {
  return (
    <div className="ck-table-wrap ck-stacked">
      <table>
        <thead>
          <tr>
            {head.map((text, index) => (
              <th
                key={text}
                scope="col"
                className={index ? "ck-num" : undefined}
              >
                {text}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.key}>
              {row.cells.map((cell, index) => (
                <td
                  key={head[index]}
                  data-label={head[index]}
                  className={index ? "ck-num" : undefined}
                >
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const CANDIDATES: [string, string][] = [
  ["all", "Live empfangene Kandidaten"],
  ["decided_in_time", "rechtzeitig entschieden"],
  ["safety_in_time", "rechtzeitig gespeichert, Sicherheitsprüfung beantwortet"],
  ["complete", "alle Prüfungen beantwortet"],
  ["complete_in_time", "vollständig und rechtzeitig"],
  ["qualified", "qualifiziert"],
];

export function Evidence({ data }: { data: EvidenceReport }) {
  return (
    <>
      <p className="sr-muted">
        Aus dem gespeicherten Bericht, Datenstand {dayTime(data.at)} Uhr, nicht
        laufend aktualisiert.
      </p>
      <Budget day={data.day} />
      <Windows data={data.windows} />
      <Stages data={data.stages} />
      <Reachable data={data.reach} />
      <Safety data={data.safety} />
      <p className="sr-muted">
        SOL/USD:{" "}
        {data.dollar.state === "DERIVED"
          ? "aus eigenen Daten ableitbar"
          : `aus eigenen Daten nicht ableitbar (${num(data.dollar.dollar_markets)} Dollar-Märkte, ${num(data.dollar.pairs)} mit Gegenkurs)`}
        .
      </p>
    </>
  );
}

function Budget({ day }: { day: EvidenceReport["day"] }) {
  const { pauses, limits, parallel } = day;
  const total = Object.values(parallel).reduce((sum, value) => sum + value, 0);
  return (
    <>
      <h3>
        Budget und Pausen <EvidenceClass state={day.state} />
      </h3>
      <p>
        {dayTime(day.from)} bis {dayTime(day.until)} Uhr:{" "}
        <b>{num(day.credits.in_window)}</b> reservierte Credits.{" "}
        {pauses.seconds
          ? `Technisch unterbrochen: ${seconds(pauses.seconds.RECONNECT ?? 0)}. Ursache unbekannt: ${seconds(pauses.seconds.UNKNOWN ?? 0)}. Angehalten: ${seconds(pauses.seconds.STOPPED ?? 0)}.`
          : "Ohne Budgetdaten sind Pausen nicht trennbar."}
      </p>
      <Table
        head={["Bindende Grenze, abgeleitet", "Pausen", "Dauer"]}
        rows={Object.entries(limits.rows).map(([key, row]) => ({
          key,
          cells: [
            limits.names[key] ?? key,
            num(row.pauses),
            seconds(row.seconds),
          ],
        }))}
      />
      <p>
        Gleichzeitig beobachtet:{" "}
        {Object.entries(parallel)
          .map(
            ([count, value]) =>
              `${count === "0" ? "kein Markt" : count} ${share(total ? value / total : null)}`,
          )
          .join(" · ")}
      </p>
      <Table
        head={["Kandidaten", "Anzahl", "Märkte", "je 1.000 Credits"]}
        rows={CANDIDATES.map(([key, text]) => {
          const row = day.candidates.rows[key];
          return {
            key,
            cells: [
              text,
              num(row?.signals),
              num(row?.markets),
              decimal(row?.per_1000, 2),
            ],
          };
        })}
      />
    </>
  );
}

function Windows({ data }: { data: EvidenceReport["windows"] }) {
  const sets: [string, WindowSet][] = [
    ["Betrieb", data.operated],
    ["Schnelle Erkennung", data.fast],
    ["dazu laufende Nachweise", data.fast_with_running_proofs],
  ];
  return (
    <Block title="Fünf Minuten vor dem Signal">
      <p>
        {num(data.markets["300"])} von {num(data.markets_seen)} beobachteten
        Märkten wurden irgendwann fünf Minuten ohne Unterbrechung beobachtet. Ob
        dabei Trades fehlten, sagt das nicht. Für ein Signal zählt nur das
        Fenster direkt davor, und nur, wenn es bei der Entscheidung schon belegt
        war.
      </p>
      {sets.map(([name, set]) => (
        <div key={name}>
          <h4>
            {name} <EvidenceClass state={set.state} />
          </h4>
          <Table
            head={[
              "Strategie",
              "Signale",
              "Fenster voll",
              "davon zur Entscheidung belegt",
              "häufigste Ursache sonst",
            ]}
            rows={Object.entries(set.strategies).map(([id, own]) => {
              const row = own.lengths["300"];
              const [cause, count] = Object.entries(data.states)
                .filter(
                  ([key]) =>
                    key !== "PROVABLE_AT_DECISION" &&
                    key !== "PROVEN_ONLY_LATER",
                )
                .map(([key]) => [key, row[key] ?? 0] as const)
                .reduce((most, next) => (next[1] > most[1] ? next : most));
              return {
                key: id,
                cells: [
                  <Strategy key="s" id={id as StrategyId} />,
                  num(own.signals),
                  num(row.before_the_signal),
                  num(row.PROVABLE_AT_DECISION),
                  count ? `${data.states[cause]} (${num(count)})` : "–",
                ],
              };
            })}
          />
        </div>
      ))}
    </Block>
  );
}

// Quantiles speak for the cases with a known end only, so their number stands beside them.
export function Counted({ all, known }: { all: number; known: number }) {
  return (
    <>
      {num(all)}
      {known < all ? (
        <small>Dauer nur von {num(known)}: bei den übrigen ist sie offen</small>
      ) : null}
    </>
  );
}

function Stages({ data }: { data: EvidenceReport["stages"] }) {
  const rows = (
    name: string,
    own: StageRow[],
    told = seconds,
    part: (value: number | null) => string = share,
  ) =>
    own
      .filter((row) => row.class === "LIVE")
      .map((row) => ({
        key: `${name}-${row.strategy}`,
        cells: [
          <Strategy key="s" id={row.strategy} />,
          <Counted key="n" all={row.signals} known={row.total.n} />,
          told(row.total.p50),
          told(row.total.p95),
          part(row.within["10"]),
          part(row.within.validity),
        ],
      }));
  // The running one is stored within the bounds of its run, and the end of them counts here:
  // a duration is the longest it can have been, a share the least.
  const head = (bound: boolean) => [
    "Strategie",
    "Signale",
    bound ? "Median, höchstens" : "Median",
    bound ? "P95, höchstens" : "P95",
    bound ? "binnen 10 s, mindestens" : "binnen 10 s",
    bound ? "in der Gültigkeit, mindestens" : "in der Gültigkeit",
  ];
  const later = data.operated.rows
    .filter((row) => row.class !== "LIVE")
    .reduce((sum, row) => sum + row.signals, 0);
  return (
    <Block title="Vom Ereignis bis zur gespeicherten Entscheidung">
      <h4>
        Betrieb <EvidenceClass state={data.operated.state} />
      </h4>
      <p className="sr-muted">
        {data.operated.before_the_service == null
          ? "Nur live empfangene Signale seit dem Start des Signaldienstes."
          : `Nur live empfangene Signale seit dem Start des Signaldienstes. Hier fehlen ${num(data.operated.before_the_service)} von davor und ${num(later)}, von denen ein Trade erst nachträglich eingelesen wurde.`}
      </p>
      <Table
        head={head(true)}
        rows={rows("operated", data.operated.rows, atMost, shareAtLeast)}
      />
      <h4>
        Schnelle Erkennung, nicht aktiv{" "}
        <EvidenceClass state={data.fast.state} />
      </h4>
      <p className="sr-muted">
        Die ganze Aufzeichnung, auch vor dem Start des Dienstes: andere Anzahlen
        als oben.
      </p>
      <Table head={head(false)} rows={rows("fast", data.fast.rows)} />
      <details>
        <summary>Zeitpunkte T0 bis T8</summary>
        <ul>
          {Object.entries(data.operated.names).map(([key, text]) => (
            <li key={key}>
              {key}: {text}
              {data.operated.unknown[key]
                ? ` – unbekannt: ${data.operated.unknown[key]}`
                : ""}
            </li>
          ))}
        </ul>
      </details>
    </Block>
  );
}

function Reachable({ data }: { data: EvidenceReport["reach"] }) {
  const block = (name: string, state: string, key: string) => {
    const own = data.rows[key] ?? {};
    return (
      <div key={key}>
        <h4>
          {name} <EvidenceClass state={state} />
        </h4>
        <Table
          head={[
            "Strategie",
            "erreichbar",
            "nicht",
            "unbekannt",
            "Hindernisse",
          ]}
          rows={Object.entries(own).map(([id, row]) => ({
            key: id,
            cells: [
              <Strategy key="s" id={id as StrategyId} />,
              num(row.YES ?? 0),
              num(row.NO ?? 0),
              num(row.UNKNOWN ?? 0),
              <span key="why" className="hb-wrap">
                {Object.entries(data.reasons)
                  .filter(([reason]) => row[reason])
                  .map(([reason, text]) => `${text} (${num(row[reason])})`)
                  .join("; ") || "–"}
              </span>,
            ],
          }))}
        />
      </div>
    );
  };
  return (
    <Block title="Einstieg 30 Sekunden nach der Speicherung">
      <p className="sr-muted">
        Erreichbar heißt: rechtzeitig gespeichert, Belege vorher da, Einstieg 30
        Sekunden nach der Speicherung noch in der Gültigkeit, Kurs belegt,
        Sicherheit belegt. Ob ein Signal die übrigen Prüfungen besteht, sagt das
        nicht. Ein Signal kann mehrere Hindernisse haben.
      </p>
      <p className="sr-muted">
        Verglichen sind {num(data.operated.compared)} von{" "}
        {num(data.operated.all)} gespeicherten Signalen: die, die auch das
        Nachspiel fand. Die Tabelle der schnellen Erkennung zählt alle Signale
        des Nachspiels, also andere. Ab wann eine Angabe lesbar war, ist
        geschätzt.
      </p>
      {block("Betrieb", "ESTIMATED", "OPERATED")}
      {block("Schnelle Erkennung, nicht aktiv", "SIMULATED", "FAST")}
    </Block>
  );
}

function Safety({ data }: { data: EvidenceReport["safety"] }) {
  const { operated } = data;
  return (
    <Block title="Sicherheitslesungen">
      <p>
        <EvidenceClass state={operated.state} /> {num(operated.readings)}{" "}
        Lesungen in Märkten mit live empfangenen Trades,{" "}
        {num(operated.used_by_a_signal)} davon lagen einem Signal rechtzeitig
        vor. {num(operated.by_signal.never ?? 0)} von {num(operated.signals)}{" "}
        Signalen dieser Märkte hatten nie eine.
        {operated.not_looked_up
          ? ` Bei ${num(operated.not_looked_up)} Signalen anderer Märkte wurde nicht nachgesehen.`
          : ""}
      </p>
      <Table
        head={[
          "Reihenfolge (simuliert)",
          "Credits",
          "vor dem Signal",
          "in der Gültigkeit",
        ]}
        rows={data.orders.map((row) => ({
          key: row.order,
          cells: [
            row.name,
            num(row.credits),
            `${num(row.before)} von ${num(row.signals)}`,
            `${num(row.in_time)} von ${num(row.signals)}`,
          ],
        }))}
      />
    </Block>
  );
}
