"use client";
import { apiNote, type Evidence, num, plain, when } from "@/lib/cockpit";
import {
  bytes,
  type Incident,
  type PartState,
  type SystemState,
} from "@/lib/data-quality";
import { usePoll } from "../use-poll";
import { useCockpit } from "./shell";
import { Empty, Facts, Panel, Read, Table, Tag } from "./ui";

// The state of the whole operation as the independent monitor saw it last. Each
// part speaks for itself: there is no overall green while one of them is down,
// and a monitor that stopped looking makes everything "unknown", not healthy.

const STATES: Record<PartState, [string, Evidence]> = {
  HEALTHY: ["In Ordnung", "measured"],
  DEGRADED: ["Eingeschränkt", "pending"],
  RECOVERING: ["Erholt sich", "pending"],
  WAITING_FOR_BUDGET: ["Wartet auf Budget", "context"],
  WAITING_FOR_DATA: ["Wartet auf Daten", "context"],
  STALE: ["Veraltet", "missing"],
  ERROR: ["Fehler", "missing"],
  STOPPED: ["Gestoppt", "missing"],
  DISABLED: ["Nicht aktiv", "excluded"],
};
const BAD: PartState[] = [
  "DEGRADED",
  "RECOVERING",
  "STALE",
  "ERROR",
  "STOPPED",
];

type Ready = Extract<SystemState, { available: true }>;

export function SystemPanel() {
  return (
    <Panel title="Systemstatus" id="system-status">
      <SystemStatus />
    </Panel>
  );
}

export function SystemStatus() {
  const { version } = useCockpit();
  const found = usePoll<SystemState>("wallets/system", 30_000, version);
  return (
    <Read polled={found} what="Systemstatus">
      {(data) =>
        data.available ? (
          <Status data={data} />
        ) : (
          <Empty>
            <strong>Zustand unbekannt.</strong>{" "}
            {data.reason.startsWith("MONITOR_NOT_RUNNING")
              ? "Die Überwachung läuft nicht. Ob Erfassung und Analyse arbeiten, zeigt nur „Wallet-Betrieb“."
              : apiNote(data.reason, 160)}
          </Empty>
        )
      }
    </Read>
  );
}

export function headline(data: Ready): { text: string; evidence: Evidence } {
  if (data.stale)
    return {
      text: "Zustand unbekannt: die Überwachung meldet sich nicht",
      evidence: "missing",
    };
  const bad = data.parts.filter((p) => BAD.includes(p.state));
  if (bad.length)
    return {
      text: `Gestört: ${bad.map((p) => p.name).join(", ")}`,
      evidence: "missing",
    };
  const waiting = data.parts.filter((p) => p.state.startsWith("WAITING"));
  return waiting.length
    ? {
        text: "Keine Störung, einzelne Teile warten planmäßig",
        evidence: "measured",
      }
    : { text: "Alle aktiven Teile arbeiten", evidence: "measured" };
}

function names(incident: Incident): string {
  const found = Object.entries(incident.parts).map(
    ([key, part]) => part.name ?? key,
  );
  return found.join(", ") || "unbekannt";
}

function minutes(incident: Incident): string {
  const end = incident.ended_at ?? incident.recovered_at;
  if (!end) return "hält an";
  const span = Date.parse(end) - Date.parse(incident.began_at);
  return `${num(Math.max(1, Math.round(span / 60_000)))} Min.`;
}

function Status({ data }: { data: Ready }) {
  const head = headline(data);
  const f = data.facts;
  const inactive = data.parts.filter((p) => p.state === "DISABLED").length;
  return (
    <div
      className="ck-system"
      data-system-status={data.stale ? "STALE" : data.overall}
    >
      <p>
        <Tag evidence={head.evidence}>{head.text}</Tag>
      </p>
      <p className="ck-note">
        Geprüft {when(data.at)}
        {inactive ? ` · ${num(inactive)} Teile nicht aktiv` : ""}
        {data.maintenance_until
          ? ` · Wartung angekündigt bis ${when(data.maintenance_until)}`
          : ""}
      </p>
      {data.incident ? (
        <div className="ck-banner" data-tone="warn" role="status">
          <strong>Störung seit {when(data.incident.began_at)}.</strong>{" "}
          Betroffen: {names(data.incident)}
        </div>
      ) : null}
      <Table
        caption="Zustand je Komponente"
        stacked
        head={[
          { text: "Komponente" },
          { text: "Zustand" },
          { text: "Lage" },
          { text: "Letzter Erfolg" },
        ]}
      >
        {data.parts.map((part) => {
          const [text, evidence] = STATES[part.state] ?? [
            part.state,
            "missing" as const,
          ];
          return (
            <tr key={part.key}>
              <td data-label="Komponente">{part.name}</td>
              <td data-label="Zustand">
                <Tag evidence={data.stale ? "excluded" : evidence}>
                  {data.stale ? `Zuletzt: ${text}` : text}
                </Tag>
              </td>
              <td data-label="Lage">{plain(part.text, 160)}</td>
              <td data-label="Letzter Erfolg">
                {part.last_success ? when(part.last_success) : "–"}
              </td>
            </tr>
          );
        })}
      </Table>
      <h3>Zuletzt erfasst</h3>
      <Facts
        items={[
          ["Letzter neuer Trade", f.last_trade ? when(f.last_trade) : "–"],
          ["Letzte neue Wallet", f.last_wallet ? when(f.last_wallet) : "–"],
          ["Letzte Speicherung", f.last_write ? when(f.last_write) : "–"],
          [
            "In den letzten 24 Stunden",
            `${num(f.trades_day)} Trades, ${num(f.wallets_day)} Wallets`,
          ],
        ]}
      />
      <h3>Ressourcen</h3>
      <Facts
        items={[
          [
            "Credits heute reserviert",
            `${num(f.credits_today)} von ${num(f.credits_limit)}`,
          ],
          ["Datenbank", bytes(f.database_bytes)],
          ["Freier Speicherplatz", bytes(f.disk_free)],
          [
            "Controller",
            f.process
              ? `${bytes(f.process.memory)} Arbeitsspeicher, CPU-Zeit ${plain(f.process.cpu_time, 20)}`
              : "unbekannt",
          ],
        ]}
      />
      <h3>Störungen und Wiederherstellung</h3>
      {data.history.length ? (
        <Table
          caption="Beendete Störungen"
          stacked
          head={[
            { text: "Beginn" },
            { text: "Dauer" },
            { text: "Betroffen" },
            { text: "Behoben" },
          ]}
        >
          {data.history.map((incident) => (
            <tr key={incident.began_at}>
              <td data-label="Beginn">{when(incident.began_at)}</td>
              <td data-label="Dauer">{minutes(incident)}</td>
              <td data-label="Betroffen">{names(incident)}</td>
              <td data-label="Behoben">
                {when(incident.ended_at ?? incident.recovered_at)}
              </td>
            </tr>
          ))}
        </Table>
      ) : (
        <p className="ck-note">
          Seit dem Start der Überwachung wurde keine Störung erfasst.
        </p>
      )}
    </div>
  );
}
