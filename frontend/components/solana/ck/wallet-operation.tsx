"use client";
import { apiNote, num, plain, short, when } from "@/lib/cockpit";
import type {
  OperationDay,
  OperationDiscovery,
  WalletOperation,
} from "@/lib/solana";
import { usePoll } from "../use-poll";
import { useCockpit } from "./shell";
import { Empty, Facts, Figure, Figures, Panel, Read, Table, Tag } from "./ui";

// The continuous wallet operation (wallet schema 7): discovery and analysis
// state, heartbeat, the last real data intake, growth and its daily history.
// Read-only and re-read every 30 s. Every figure is a stored record: days
// without a record are not drawn, nothing is back-filled, and "new" means
// first received by this system (the database import time is shown apart).

const CONTROLLER: Record<string, string> = {
  STARTING: "Startet",
  RUNNING: "Analysiert",
  WAITING_FOR_WORK: "Wartet auf neue Arbeit",
  WAITING_FOR_BUDGET: "Pausiert: Budget",
  COOLDOWN: "Pausiert: Provider-Rate-Limit",
  RECOVERING: "Pausiert: Wiederanlauf",
  STOPPED: "Gestoppt",
  ERROR: "Fehler: angehalten",
  NOT_REPORTING: "Meldet sich nicht (Status veraltet)",
};

const DISCOVERY: Record<string, string> = {
  STARTING: "Startet",
  WATCHING: "Aktiv: beobachtet Märkte",
  IDLE: "Aktiv: kein Markt bereit",
  WAITING_FOR_BUDGET: "Pausiert: Budget",
  RECONNECTING: "Verbindet neu",
  RECOVERING: "Wiederanlauf nach Fehler",
  STOPPED: "Gestoppt",
  ERROR: "Fehler",
};

const STEP: Record<string, string> = {
  WINDOW_RUNNING: "Analysefenster läuft",
  RESUME_WAITING_FOR_BUDGET: "Weiter, sobald Budget frei ist",
  RESUME_WAITING_FOR_WORK: "Prüft erneut auf neue Wallets",
  RESUME_COOLDOWN: "Weiter nach der Abkühlphase",
  RESUME_RECOVERING: "Neuer Versuch nach Wartezeit",
  NONE_UNTIL_OPERATOR: "Keiner – wartet auf den Betreiber",
  UNKNOWN_NOT_REPORTING: "Unbekannt – der Controller meldet sich nicht",
  STARTING: "Startet",
};

const REASON: Record<string, string> = {
  "BUDGET:SERIES_DAY": "Tagesgrenze der Serie",
  "BUDGET:DAY_PACING": "Tagesverteilung (nicht alles nach Mitternacht)",
  "BUDGET:CONSUMER_DAY": "WALLET_INTEL-Tagesanteil",
  "BUDGET:LEDGER_DAY": "Ledger-Tagesgrenze",
  "CAP:PACED": "Tagesverteilung der Discovery",
  "CAP:CONSUMER_DAY": "DISCOVERY-Tagesanteil",
  "CAP:SERIES_DISCOVERY_DAY": "Discovery-Tagesgrenze der Serie",
  "CAP:SERIES_DISCOVERY_TOTAL": "Discovery-Gesamtgrenze der Serie",
  NO_CANDIDATES: "keine neuen Kandidaten",
  DAY_WALLET_CAP: "Tageshöchstzahl neuer Wallets erreicht",
  SERIES_WALLET_CAP: "Wallet-Grenze der Serie erreicht",
  STOP_REQUESTED: "Stopp angefordert",
  SERIES_REVOKED: "Serie widerrufen",
  NO_MARKET_READY: "kein Markt bereit",
};

function reason(code: string | null | undefined): string {
  if (!code) return "";
  return REASON[code] ?? plain(code, 60);
}

function age(at: string | null | undefined): string {
  if (!at) return "unbekannt";
  const seconds = Math.round((Date.now() - new Date(at).getTime()) / 1000);
  if (!Number.isFinite(seconds)) return "unbekannt";
  if (seconds < 120) return `vor ${num(Math.max(0, seconds))} s`;
  if (seconds < 7200) return `vor ${num(Math.round(seconds / 60))} min`;
  return `vor ${num(Math.round(seconds / 3600))} h`;
}

export function OperationPanel() {
  const { version } = useCockpit();
  const found = usePoll<WalletOperation>("wallets/operation", 30_000, version);
  return (
    <Panel title="Wallet-Betrieb" id="wallet-operation">
      <Read polled={found} what="Wallet-Betrieb">
        {(data) =>
          !data.available ? (
            <Empty>
              <strong>Betriebsstatus nicht verfügbar.</strong>{" "}
              {apiNote(data.reason, 160)}
            </Empty>
          ) : (
            <OperationBody data={data} />
          )
        }
      </Read>
    </Panel>
  );
}

function discoveryText(
  discovery: OperationDiscovery | null | undefined,
  reporting: boolean,
): { text: string; evidence: "measured" | "context" | "missing" } {
  if (!discovery)
    return {
      text: "Nicht aktiv (laufende Serie ohne Discovery-Freigabe)",
      evidence: "context",
    };
  if (!reporting)
    return { text: "Meldet sich nicht (Status veraltet)", evidence: "missing" };
  const label = DISCOVERY[discovery.state] ?? plain(discovery.state, 40);
  const why = reason(discovery.reason);
  return {
    text: why ? `${label} · ${why}` : label,
    evidence:
      discovery.state === "WATCHING" || discovery.state === "IDLE"
        ? "measured"
        : discovery.state === "ERROR"
          ? "missing"
          : "context",
  };
}

function OperationBody({ data }: { data: WalletOperation }) {
  const controller = data.controller;
  const growth = data.growth;
  const budget = data.discovery_budget;
  const discovery = data.discovery;
  const reporting = controller?.reporting ?? false;
  const disc = discoveryText(discovery, reporting);
  const state = controller?.state ?? null;
  const analysis = state
    ? `${CONTROLLER[state] ?? plain(state, 40)}${
        controller?.reason ? ` · ${reason(controller.reason)}` : ""
      }`
    : "Kein Controller hat sich gemeldet";
  const step = data.next_step;
  const lastIntake =
    growth?.last_live_trade_at ?? growth?.last_trade_received_at ?? null;
  return (
    <>
      <div className="ck-op-status" data-wallet-operation="status">
        <Facts
          items={[
            [
              "Discovery",
              <Tag key="d" evidence={disc.evidence}>
                {disc.text}
              </Tag>,
            ],
            [
              "Analyse",
              <Tag
                key="a"
                evidence={
                  state === "RUNNING"
                    ? "measured"
                    : state === "ERROR" || state === "NOT_REPORTING" || !state
                      ? "missing"
                      : "context"
                }
              >
                {analysis}
              </Tag>,
            ],
            [
              "Herzschlag",
              controller?.heartbeat_at
                ? `${age(controller.heartbeat_at)} (${when(controller.heartbeat_at)})`
                : "unbekannt",
            ],
            [
              "Letzte echte Datenaufnahme",
              lastIntake
                ? `${age(lastIntake)} · ${
                    growth?.last_live_trade_at
                      ? "Live-Stream"
                      : "Import/Anreicherung"
                  }`
                : "noch keine",
            ],
            [
              "Marktbeobachtung",
              discovery && discovery.watching.length
                ? discovery.watching.map((mint) => short(mint)).join(", ")
                : "keine",
            ],
            [
              "Aktuelle Wallet",
              controller?.current_wallet
                ? short(controller.current_wallet)
                : "keine",
            ],
            [
              "Nächster Schritt",
              step
                ? `${STEP[step.code] ?? plain(step.code, 40)}${
                    step.at ? ` · ${when(step.at)}` : ""
                  }`
                : "unbekannt",
            ],
            [
              "Discovery-Budget heute",
              budget
                ? `${num(budget.reserved_today)} reserviert · ${budget.estimated_today} geschätzt · abgerechnet unbekannt`
                : "unbekannt",
            ],
            ["Serie", controller?.series_id ?? "keine"],
          ]}
        />
      </div>
      {growth ? (
        <Figures>
          <Figure
            value={num(growth.unique_addresses)}
            label="Eindeutige Adressen"
            hint={`${num(growth.registered)} im Register · ${num(growth.traders)} Trader · jede Adresse einmal`}
            evidence="measured"
          />
          <Figure
            value={`${num(growth.new_traders_today)} / ${num(growth.new_traders_7d)} / ${num(growth.new_traders_30d)}`}
            label="Neue Trader heute / 7 T / 30 T"
            hint={`zuerst empfangen; heute importiert: ${num(growth.imported_today)}`}
            evidence="measured"
          />
          <Figure
            value={num(growth.recurring_traders)}
            label="Wiederkehrende Trader"
            hint="Trades an mindestens zwei UTC-Tagen"
            evidence="derived"
          />
          <Figure
            value={num(growth.trades_today)}
            label="Trades heute"
            hint={`${num(growth.trades_live)} aus dem Live-Stream insgesamt`}
            evidence="measured"
          />
          <Figure
            value={num(growth.creators)}
            label="Ersteller"
            hint="belegte oder vom Anbieter genannte Ersteller-Rollen"
            evidence="measured"
          />
          <Figure
            value={`${num(growth.in_queue)} / ${num(growth.pending_intake)}`}
            label="In Analyse / ausstehend"
            hint={`automatisch aufgenommen: ${num(growth.auto_admitted)}`}
            evidence="measured"
          />
          <Figure
            value={num(growth.analysed)}
            label="Vollständig bearbeitete Aufgaben"
            hint="Wallets, deren Analyseaufgaben alle erledigt sind"
            evidence="measured"
          />
          <Figure
            value={num(growth.improved_history)}
            label="Verbesserte Historien"
            hint="Wallets mit durch die Anreicherung ergänzten Trades"
            evidence="measured"
          />
          <Figure
            value={num(growth.bot_like)}
            label="Bot-ähnlich markiert"
            hint="Verhaltenshinweis, nicht gelöscht, keine Identität"
            evidence="derived"
          />
        </Figures>
      ) : null}
      <History days={data.history ?? []} />
      <p className="ck-note">
        Neu heißt: von diesem System zuerst empfangen. Historische Importe
        zählen getrennt. Credits: reserviert (Ledger), geschätzt (Tarif) und
        abgerechnet (unbekannt, bis der Anbieter es nennt) bleiben getrennt.
        Keine Aussage über Profitabilität.
      </p>
    </>
  );
}

function Bar({ value, max }: { value: number; max: number }) {
  const width = max > 0 ? Math.round((value / max) * 100) : 0;
  return (
    <span className="ck-op-bar" aria-hidden="true">
      <span style={{ width: `${width}%` }} />
    </span>
  );
}

function History({ days }: { days: OperationDay[] }) {
  if (!days.length)
    return <Empty>Noch kein Tag mit aufgezeichneter Aktivität.</Empty>;
  const maxNew = Math.max(...days.map((day) => day.new_traders));
  const maxTrades = Math.max(...days.map((day) => day.new_trades));
  return (
    <Table
      caption="Verlauf je UTC-Tag"
      stacked
      head={[
        { text: "Tag" },
        { text: "Neue Trader", numeric: true },
        { text: "Trader kumuliert", numeric: true },
        { text: "Neue Trades", numeric: true },
        { text: "davon Historie ergänzt", numeric: true },
        { text: "Discovery-Credits reserviert", numeric: true },
        { text: "Credits je neuem Trader", numeric: true },
      ]}
    >
      {days.map((day) => (
        <tr key={day.day}>
          <td data-label="Tag">{day.day}</td>
          <td className="ck-num" data-label="Neue Trader">
            {num(day.new_traders)} <Bar value={day.new_traders} max={maxNew} />
          </td>
          <td className="ck-num" data-label="Trader kumuliert">
            {num(day.cumulative_traders)}
          </td>
          <td className="ck-num" data-label="Neue Trades">
            {num(day.new_trades)} <Bar value={day.new_trades} max={maxTrades} />
          </td>
          <td className="ck-num" data-label="davon Historie ergänzt">
            {num(day.history_trades_added)}
          </td>
          <td className="ck-num" data-label="Discovery-Credits reserviert">
            {num(day.discovery_credits_reserved)}
          </td>
          <td className="ck-num" data-label="Credits je neuem Trader">
            {day.reserved_per_new_trader === null
              ? "–"
              : num(day.reserved_per_new_trader)}
          </td>
        </tr>
      ))}
    </Table>
  );
}
