"use client";
import {
  ALL_RUNS,
  change,
  clock,
  label,
  num,
  plain,
  short,
  when,
  withRun,
  type DepthUnavailable,
  type LaunchDepth,
  type RunDepth,
} from "@/lib/cockpit";
import { useCockpit, useRead } from "../shell";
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

// The depth collection of one run (discovery schema 4, LIVE04): followed
// launches, trade windows, holder series and creator funding. Older runs had
// no depth collection and say so; nothing here is estimated.

const TASK_NEEDS: Record<string, string> = {
  EARLY_OBSERVATION: "Frühbeobachtung (Kurve)",
  TRADE_ACTIVITY: "Handelsfluss",
  HOLDER_CAPTURE: "Halterreihe",
  WALLET_DEEPENING: "Wallet-Funding",
};

const TASK_STATES: Record<string, string> = {
  DONE: "Erledigt",
  PARTIAL: "Teilweise",
  PLANNED: "Geplant, nicht mehr ausgeführt",
  SKIPPED_NO_CHANGE: "Übersprungen: Kurve unverändert",
  NOT_RUN_BUDGET: "Nicht ausgeführt: Budget",
  NOT_RUN_RATE: "Nicht ausgeführt: Rate",
  SHED_BACKPRESSURE: "Verworfen: Rückstau",
  MISSED_DEADLINE: "Frist verpasst",
  PROVIDER_ERROR: "Providerfehler",
  WINDOW_CLOSED: "Fenster geschlossen",
  NOT_APPLICABLE: "Nicht anwendbar",
};

const WINDOW_STATES: Record<string, string> = {
  COMPLETE: "Vollständig gelesen",
  CURVE_UNCHANGED: "Kurve unverändert (keine Trades erwartet)",
  INCOMPLETE: "Unvollständig gelesen",
};

const FUNDING: Record<string, string> = {
  FUNDING_FOUND: "Geldgeber gefunden",
  NO_FUNDING_IN_OLDEST: "Kein Funding in ältester gelesener Seite",
  NO_HISTORY: "Keine Historie",
  HISTORY_TRUNCATED: "Historie abgeschnitten",
  FUNDING_UNREADABLE: "Funding nicht lesbar",
};

function need(code: string) {
  return TASK_NEEDS[code] ?? label(code);
}

function state(code: string) {
  return TASK_STATES[code] ?? label(code);
}

function share(value: string | null | undefined) {
  if (value === null || value === undefined) return "unbekannt";
  const number = Number(value);
  if (!Number.isFinite(number)) return "unbekannt";
  return `${new Intl.NumberFormat("de-DE", { maximumFractionDigits: 1 }).format(number * 100)} %`;
}

// The creator's holding in one holder read: its share where the largest
// accounts show it (LIVE05); outside them it is below the smallest one seen,
// never zero. Older reads only say whether the creator was among them.
function creatorHolding(read: LaunchDepth["holders"][number]) {
  if (read.creator_holding === "AMONG_LARGEST")
    return share(read.creator_held_share);
  if (read.creator_holding === "NOT_AMONG_LARGEST") return "nicht unter Top 20";
  if (read.creator_holding === "CREATOR_UNKNOWN") return "Ersteller unbekannt";
  if (read.creator_among_top === null) return "unbekannt";
  return read.creator_among_top ? "unter Top 20" : "nicht unter Top 20";
}

function unavailableText(found: DepthUnavailable) {
  if (found.reason.startsWith("NO_DEPTH_COLLECTION:"))
    return "Dieser Lauf hatte keine Tiefenerhebung (Datenbank unter Schema 4: LIVE02 und LIVE03 haben weder Trades noch Halterreihen noch Funding-Historien erhoben).";
  if (found.reason === "NO_DEPTH_COLLECTION_IN_THIS_RUN")
    return "Dieser Lauf hat keine Launches zur Tiefenerhebung ausgewählt.";
  if (found.reason.startsWith("NOT_FOLLOWED"))
    return "Dieser Launch wurde nicht zur Tiefenerhebung ausgewählt: keine Trades, Halterreihe oder Funding-Historie erhoben.";
  return plain(found.reason, 200);
}

export function RunDepthPanel() {
  const { run } = useCockpit();
  const found = useRead<RunDepth | DepthUnavailable>(
    run === ALL_RUNS ? null : withRun("depth", run),
  );
  if (run === ALL_RUNS)
    return (
      <Panel title="Tiefenerhebung" id="depth">
        <Empty>
          Eine Tiefenerhebung gehört zu genau einem Lauf. Wählen Sie oben einen
          Lauf.
        </Empty>
      </Panel>
    );
  return (
    <Panel title="Tiefenerhebung" id="depth">
      <Read polled={found} what="Tiefenerhebung">
        {(depth) =>
          !depth.available ? (
            <Empty>{unavailableText(depth)}</Empty>
          ) : (
            <RunDepthBody depth={depth} />
          )
        }
      </Read>
    </Panel>
  );
}

function RunDepthBody({ depth }: { depth: RunDepth }) {
  const windows = Object.values(depth.windows).reduce((a, b) => a + b, 0);
  return (
    <>
      <Figures>
        <Figure
          value={num(depth.followed.length)}
          label="Verfolgte Launches"
          evidence="measured"
        />
        <Figure
          value={`${num(depth.trades.buys)} / ${num(depth.trades.sells)}`}
          label="Käufe / Verkäufe dekodiert"
          hint="Untergrenze, wo Fenster unvollständig sind"
          evidence="measured"
        />
        <Figure
          value={`${num(depth.windows.COMPLETE ?? 0)} von ${num(windows)}`}
          label="Handelsfenster vollständig gelesen"
          evidence="derived"
        />
        <Figure
          value={num(depth.task_cost.reserved_credits)}
          label="Reservierte Credits (Aufgaben)"
          hint="Reservierung, keine Rechnung"
          evidence="context"
        />
      </Figures>
      <Table
        caption="Aufgaben der Tiefenerhebung nach Art und Ausgang"
        head={[
          { text: "Art" },
          { text: "Ausgang" },
          { text: "Anzahl", numeric: true },
        ]}
      >
        {Object.entries(depth.tasks).flatMap(([kind, states]) =>
          Object.entries(states).map(([name, count]) => (
            <tr key={`${kind}-${name}`}>
              <td>{need(kind)}</td>
              <td>
                <Tag
                  evidence={
                    name === "DONE"
                      ? "measured"
                      : name === "PARTIAL" || name === "SKIPPED_NO_CHANGE"
                        ? "derived"
                        : name === "NOT_APPLICABLE"
                          ? "context"
                          : "missing"
                  }
                >
                  {state(name)}
                </Tag>
              </td>
              <td className="ck-num">{num(count)}</td>
            </tr>
          )),
        )}
      </Table>
      <Table
        caption="Verfolgte Launches"
        head={[
          { text: "Rang", numeric: true },
          { text: "Token" },
          { text: "Erkannt" },
          { text: "Käufe", numeric: true },
          { text: "Verkäufe", numeric: true },
          { text: "Fenster" },
          { text: "Halter-Lesungen", numeric: true },
          { text: "Ersteller-Funding" },
        ]}
      >
        {depth.followed.map((item) => (
          <tr key={item.launch_id}>
            <td className="ck-num">{num(item.rank)}</td>
            <td>
              {plain(item.symbol, 16)}{" "}
              <span className="ck-mono ck-note">{short(item.mint)}</span>
              {item.rule === "mayhem-targeted-v1" ? (
                <>
                  {" "}
                  <Tag evidence="measured">Mayhem gezielt</Tag>
                </>
              ) : null}
            </td>
            <td>{clock(item.detected_at)}</td>
            <td className="ck-num">{num(item.buys)}</td>
            <td className="ck-num">{num(item.sells)}</td>
            <td>
              {Object.entries(item.windows)
                .map(
                  ([name, count]) =>
                    `${num(count)} ${WINDOW_STATES[name] ?? name}`,
                )
                .join(", ") || "keine"}
            </td>
            <td className="ck-num">{num(item.holder_reads)}</td>
            <td>
              {item.creator_funding
                ? (FUNDING[item.creator_funding] ?? label(item.creator_funding))
                : "nicht erhoben"}
            </td>
          </tr>
        ))}
      </Table>
      <p className="ck-note">
        Ein unvollständig gelesenes Fenster zählt nur Untergrenzen; fehlende
        Trades sind unbekannt, nicht null. Eine Funding-Beziehung belegt einen
        Transfer, keine gemeinsame Kontrolle.
      </p>
      <Details summary="Technische Details: Lauf-Budget, Nachweise, Gründe">
        <Facts
          items={[
            ["Freigabe", depth.claim?.approval_key ?? "unbekannt"],
            ["Beansprucht", when(depth.claim?.claimed_at)],
            [
              "Code-Version",
              <span key="c" className="ck-mono">
                {depth.claim?.code_version ?? "unbekannt"}
              </span>,
            ],
            [
              "Limits-Digest",
              <span key="d" className="ck-mono">
                {short(depth.claim?.limits_digest)}
              </span>,
            ],
            ...depth.run_budget.map((row): [string, string] => [
              `Lauf-Budget ${row.provider}`,
              `${num(row.credits_reserved)} von ${num(row.credits_limit)} Credits reserviert, ${num(row.requests)} von ${num(row.requests_limit)} Anfragen${row.exhausted ? `, Stopp: ${plain(row.exhausted, 80)}` : ""}`,
            ]),
            [
              "Häufigste Gründe",
              Object.entries(depth.task_reasons)
                .slice(0, 8)
                .map(
                  ([reason, count]) => `${plain(reason, 80)} (${num(count)})`,
                )
                .join("; ") || "keine",
            ],
            [
              "Datenbank",
              depth.database
                ? `${depth.database} (Schema ${depth.schema_version})`
                : `Schema ${depth.schema_version}`,
            ],
          ]}
        />
      </Details>
    </>
  );
}

export function LaunchDepthSection({ id }: { id: string }) {
  const found = useRead<LaunchDepth | DepthUnavailable>(`launches/${id}/depth`);
  return (
    <>
      <h3>Tiefenerhebung</h3>
      <Read polled={found} what="Tiefenerhebung des Launches">
        {(depth) =>
          !depth.available ? (
            <Empty>{unavailableText(depth)}</Empty>
          ) : (
            <LaunchDepthBody depth={depth} />
          )
        }
      </Read>
    </>
  );
}

function LaunchDepthBody({ depth }: { depth: LaunchDepth }) {
  return (
    <>
      <Facts
        items={[
          ["Rang der Auswahl", num(depth.rank)],
          ["Verfolgt bis", when(depth.follow_until)],
          [
            "Trades",
            `${num(depth.trades.length)}${depth.trades_truncated_in_view ? ` (erste ${num(depth.trades_shown_limit)} gezeigt)` : ""}`,
          ],
        ]}
      />
      <h4>Handelsfenster</h4>
      {depth.windows.length === 0 ? (
        <Empty>Keine Handelsfenster erhoben.</Empty>
      ) : (
        <Table
          caption="Handelsfenster des Launches"
          head={[
            { text: "Ende" },
            { text: "Lesung" },
            { text: "Trades", numeric: true },
            { text: "Käufe", numeric: true },
            { text: "Verkäufe", numeric: true },
            { text: "Käufer", numeric: true },
            { text: "Kursänderung", numeric: true },
          ]}
        >
          {depth.windows.map((window) => (
            <tr key={window.end}>
              <td>{clock(window.end)}</td>
              <td>
                <Tag
                  evidence={
                    window.complete
                      ? "measured"
                      : window.curve_unchanged
                        ? "context"
                        : "missing"
                  }
                >
                  {window.complete
                    ? "Vollständig"
                    : window.curve_unchanged
                      ? "Kurve unverändert"
                      : `Unvollständig${window.incomplete_reasons?.length ? `: ${window.incomplete_reasons.map((reason) => plain(reason, 40)).join(", ")}` : ""}`}
                </Tag>
              </td>
              <td className="ck-num">{num(window.trades)}</td>
              <td className="ck-num">{num(window.buys)}</td>
              <td className="ck-num">{num(window.sells)}</td>
              <td className="ck-num">{num(window.unique_buyers)}</td>
              <td className="ck-num">{change(window.price_change)}</td>
            </tr>
          ))}
        </Table>
      )}
      <h4>Halterreihe</h4>
      {depth.holders.length === 0 ? (
        <Empty>Keine Halter-Lesung erhoben.</Empty>
      ) : (
        <Table
          caption="Halterkonzentration je Lesung (größte Token-Konten, ohne Bonding Curve)"
          head={[
            { text: "Lesung" },
            { text: "Versatz", numeric: true },
            { text: "Top 1", numeric: true },
            { text: "Top 10", numeric: true },
            { text: "In der Kurve", numeric: true },
            { text: "Ersteller" },
          ]}
        >
          {depth.holders.map((read) => (
            <tr key={read.read_at}>
              <td>{clock(read.read_at)}</td>
              <td className="ck-num">
                {read.offset_seconds === null
                  ? "unbekannt"
                  : `${num(read.offset_seconds)} s`}
              </td>
              <td className="ck-num">{share(read.top1_share_excl_curve)}</td>
              <td className="ck-num">{share(read.top10_share_excl_curve)}</td>
              <td className="ck-num">{share(read.curve_held_share)}</td>
              <td>{creatorHolding(read)}</td>
            </tr>
          ))}
        </Table>
      )}
      <h4>Funding</h4>
      {depth.funding.length === 0 ? (
        <Empty>Keine Funding-Historie erhoben.</Empty>
      ) : (
        <Table
          caption="Funding-Kette des Erstellers"
          head={[
            { text: "Tiefe", numeric: true },
            { text: "Wallet" },
            { text: "Ergebnis" },
            { text: "Geldgeber" },
            { text: "Signaturen", numeric: true },
          ]}
        >
          {depth.funding.map((row) => (
            <tr key={`${row.depth}-${row.wallet}`}>
              <td className="ck-num">{num(row.depth)}</td>
              <td className="ck-mono">{short(row.wallet)}</td>
              <td>
                <Tag
                  evidence={
                    row.coverage === "FUNDING_FOUND" ? "measured" : "missing"
                  }
                >
                  {FUNDING[row.coverage] ?? label(row.coverage)}
                </Tag>
              </td>
              <td className="ck-mono">
                {row.funder ? short(row.funder) : "unbekannt"}
              </td>
              <td className="ck-num">{num(row.history_signatures)}</td>
            </tr>
          ))}
        </Table>
      )}
      <p className="ck-note">
        Gemessene Lesungen dieses Laufs; ein Geldgeber ist eine
        Transferbeziehung, kein Betrugsbeweis.
      </p>
      <Details summary="Technische Details: dekodierte Ereignisse und Aufgaben">
        {depth.trades.length === 0 ? (
          <Empty>Keine Trades dekodiert.</Empty>
        ) : (
          <Table
            caption="Dekodierte Trades (aus gelesenen Transaktionen)"
            head={[
              { text: "Zeit" },
              { text: "Seite" },
              { text: "Händler" },
              { text: "Slot", numeric: true },
              { text: "Zeitbasis" },
            ]}
          >
            {depth.trades.map((trade) => (
              <tr key={`${trade.signature}-${trade.event_index}`}>
                <td>{clock(trade.occurred_at ?? trade.received_at)}</td>
                <td>{trade.side === "BUY" ? "Kauf" : "Verkauf"}</td>
                <td className="ck-mono">{short(trade.trader)}</td>
                <td className="ck-num">{num(trade.slot)}</td>
                <td>{trade.occurred_at_basis ?? "unbekannt"}</td>
              </tr>
            ))}
          </Table>
        )}
        <Table
          caption="Aufgaben dieses Launches"
          head={[
            { text: "Fällig" },
            { text: "Art" },
            { text: "Ausgang" },
            { text: "Anfragen", numeric: true },
          ]}
        >
          {depth.tasks.map((task, index) => (
            <tr key={`${task.need}-${task.due_at}-${index}`}>
              <td>{clock(task.due_at)}</td>
              <td>{need(task.need)}</td>
              <td>
                {state(task.state)}
                {task.reason ? ` (${plain(task.reason, 60)})` : ""}
              </td>
              <td className="ck-num">{num(task.requests)}</td>
            </tr>
          ))}
        </Table>
      </Details>
    </>
  );
}
