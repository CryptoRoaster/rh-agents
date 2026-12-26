"use client";
import { apiNote, num, plain, short, when } from "@/lib/cockpit";
import type {
  OperationDay,
  OperationDiscovery,
  PermanentOperation,
  WalletOperation,
} from "@/lib/solana";
import { usePoll } from "../use-poll";
import { useCockpit } from "./shell";
import { Empty, Facts, Figure, Figures, Panel, Read, Table, Tag } from "./ui";

// The permanent wallet operation (wallet schema 8, earlier the continuous
// series of schema 7): discovery and analysis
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
  "CAP:DISCOVERY_MONTH": "Discovery-Monatsgrenze",
  "BUDGET:OPERATION_MONTH": "Monatsgrenze der Analyse (weiter am Monatsersten)",
  "BUDGET:BILLING": "keine laufende Abrechnungsperiode (wartet)",
  "BUDGET:MONTH": "Ledger-Monatsgrenze",
  MONTH_WALLET_CAP: "Monatshöchstzahl neuer Wallets erreicht",
  WINDOW_LEFT_OPEN: "offenes Fenster nach Absturz wird abgewartet",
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

// A decimal string from the API ("740.000" = 740 credits): read as a number,
// never shown raw (a German reader takes "740.000" for 740 thousand).
function credits(value: string | null | undefined): string {
  const parsed = Number(value);
  return value !== null && value !== undefined && Number.isFinite(parsed)
    ? num(Math.round(parsed * 10) / 10)
    : "unbekannt";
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
                ? `${num(budget.reserved_today)} reserviert · ${credits(budget.estimated_today)} geschätzt · abgerechnet unbekannt`
                : "unbekannt",
            ],
            ["Fehler und Wiederanlauf", recovery(data)],
            [
              controller?.mode === "PERMANENT" ? "Betriebsfreigabe" : "Serie",
              controller?.series_id
                ? `${controller.series_id}${
                    controller.mode === "PERMANENT"
                      ? " · unbefristet, jederzeit widerrufbar"
                      : " · befristete Serie"
                  }`
                : "keine",
            ],
          ]}
        />
      </div>
      {data.operation ? <Permanent op={data.operation} /> : null}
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

function recovery(data: WalletOperation): string {
  const controller = data.controller;
  const discovery = data.discovery;
  const parts: string[] = [];
  parts.push(`${num(controller?.recoveries ?? 0)} automatische Wiederanläufe`);
  if (discovery)
    parts.push(`${num(discovery.reconnects)} Neuverbindungen der Discovery`);
  const errors = discovery
    ? Object.values(discovery.errors).reduce((sum, value) => sum + value, 0)
    : 0;
  if (errors) parts.push(`${num(errors)} Discovery-Fehlerereignisse`);
  if (controller?.database_fault)
    parts.push(
      `Datenbank gerade nicht erreichbar (${controller.database_fault})`,
    );
  return parts.join(" · ");
}

const LIFECYCLE: Array<[string, string]> = [
  ["NEW", "Neu entdeckt"],
  ["QUEUED", "Vorgemerkt"],
  ["IN_ANALYSIS", "In Analyse"],
  ["PARTIAL", "Teilweise analysiert"],
  ["SUFFICIENT", "Ausreichend belegt"],
  ["REFRESH_DUE", "Aktualisierung fällig"],
  ["DEFERRED", "Vorübergehend zurückgestellt"],
  ["BLOCKED", "Technisch blockiert"],
  ["INACTIVE", "Inaktiv"],
  ["NOT_A_WALLET", "Keine Wallet (PDA/Token-Konto)"],
];

const ORIGIN: Record<string, string> = {
  MARKET_OBSERVATION: "Marktbeobachtung (live)",
  HISTORICAL_IMPORT: "Historischer Import",
  HISTORY_ENRICHMENT: "Historien-Anreicherung",
};

function ratio(value: number | null, unit = ""): string {
  return value === null ? "–" : `${num(value)}${unit}`;
}

function Permanent({ op }: { op: PermanentOperation }) {
  const lifecycle = op.lifecycle;
  const total = Object.values(lifecycle).reduce((sum, v) => sum + v, 0);
  const max = Math.max(1, ...Object.values(lifecycle));
  const eff = op.efficiency;
  const q = op.quality;
  const tx = q.transactions;
  return (
    <div data-wallet-operation="permanent">
      <Figures>
        <Figure
          value={num(op.populations.wallets)}
          label="Wallet-Bestand"
          hint={`signierfähige Trader, dedupliziert · ${num(op.populations.traders)} Trader-Adressen · ${num(op.populations.register)} im Register (alle Rollen) · ${num(op.populations.not_wallets)} PDAs/Token-Konten getrennt`}
          evidence="measured"
        />
        <Figure
          value={num(op.new_traders_24h)}
          label="Neue Trader in 24 h"
          hint="zuerst empfangen, gleitende 24 Stunden"
          evidence="measured"
        />
        <Figure
          value={`${num(op.queue.open_items)} / ${num(op.queue.open_wallets)}`}
          label="Warteschlange: Aufgaben / Wallets"
          hint={`in Analyse: ${op.queue.in_analysis.length ? op.queue.in_analysis.map((a) => short(a)).join(", ") : "keine"}`}
          evidence="measured"
        />
        <Figure
          value={`${num(q.sufficient)} / ${num(q.partial)}`}
          label="Ausreichend / teilweise analysiert"
          hint="ausreichend: Evidenzregel erfüllt (geschlossene Positionen, Abgleich der Verkäufe)"
          evidence="measured"
        />
        <Figure
          value={
            op.analysis.last_success_at
              ? age(op.analysis.last_success_at)
              : "noch keine"
          }
          label="Letzte erfolgreiche Analyse"
          hint={`heute ${num(op.analysis.windows_today)} Fenster · ${num(op.analysis.trades_added_today)} Trades ergänzt`}
          evidence="measured"
        />
        <Figure
          value={`${num(op.budget.enrichment_reserved_today)}`}
          label="Analyse-Credits heute reserviert"
          hint={`${num(op.budget.enrichment_requests_today)} Anfragen · abgerechnet unbekannt (nennt der Anbieter)`}
          evidence="measured"
        />
      </Figures>
      <Figures>
        <Figure
          value={ratio(eff.reserved_per_new_wallet)}
          label="Credits je neuer Wallet"
          hint={`Discovery, reserviert, ${eff.days} Tage`}
          evidence="derived"
        />
        <Figure
          value={ratio(eff.reserved_per_added_trade)}
          label="Credits je ergänztem Trade"
          hint={`Analyse, reserviert, ${eff.days} Tage`}
          evidence="derived"
        />
        <Figure
          value={ratio(eff.reserved_per_newly_sufficient_wallet)}
          label="Credits je zusätzlich auswertbarer Wallet"
          hint="reserviert je Wallet, die ausreichend belegt wurde"
          evidence="derived"
        />
        <Figure
          value={num(eff.avoided_requests)}
          label="Vermiedene Provider-Abfragen"
          hint="schon gespeicherte oder gecachte Transaktionen, übersprungene Kontolisten"
          evidence="measured"
        />
        <Figure
          value={
            eff.cache_hit_rate === null
              ? "–"
              : `${num(Math.round(eff.cache_hit_rate * 1000) / 10)} %`
          }
          label="Cache-Trefferquote"
          hint="bekannt oder gecacht ÷ (bekannt + abgerufen)"
          evidence="derived"
        />
      </Figures>
      <Table
        caption={`Lebenszyklus der Wallets (${num(total)})`}
        stacked
        head={[{ text: "Zustand" }, { text: "Wallets", numeric: true }]}
      >
        {LIFECYCLE.map(([key, label]) => (
          <tr key={key}>
            <td data-label="Zustand">{label}</td>
            <td className="ck-num" data-label="Wallets">
              {num(lifecycle[key] ?? 0)}{" "}
              <Bar value={lifecycle[key] ?? 0} max={max} />
            </td>
          </tr>
        ))}
      </Table>
      <Table
        caption="Wachstum nach Herkunft (erste empfangene Quelle je Trader)"
        stacked
        head={[
          { text: "Tag" },
          { text: ORIGIN.MARKET_OBSERVATION, numeric: true },
          { text: ORIGIN.HISTORICAL_IMPORT, numeric: true },
          { text: ORIGIN.HISTORY_ENRICHMENT, numeric: true },
        ]}
      >
        {op.origin.by_day.map((day) => (
          <tr key={String(day.day)}>
            <td data-label="Tag">{String(day.day)}</td>
            {Object.keys(ORIGIN).map((key) => (
              <td className="ck-num" key={key} data-label={ORIGIN[key]}>
                {num(Number(day[key] ?? 0))}
              </td>
            ))}
          </tr>
        ))}
      </Table>
      <Facts
        items={[
          [
            "Herkunft insgesamt",
            Object.entries(ORIGIN)
              .map(
                ([key, label]) => `${label}: ${num(op.origin.total[key] ?? 0)}`,
              )
              .join(" · "),
          ],
          [
            "Transaktionen",
            `${num(tx.TRADE ?? 0)} Trades · ${num(tx.UNSUPPORTED ?? 0)} nicht unterstützt · ${num(tx.NO_TOKEN_CHANGE ?? 0)} ohne Token-Bewegung`,
          ],
          [
            "Datenqualität",
            `${num(q.missing_cost_basis)} Wallets mit fehlender Kostenbasis · ${num(q.items_failed_or_skipped)} Aufgaben fehlgeschlagen/übersprungen · ${num(q.unsupported_7d)} nicht unterstützte Transaktionen (7 T)`,
          ],
          [
            "Ausreichend belegt geworden",
            q.became_sufficient_by_day.length
              ? q.became_sufficient_by_day
                  .map((d) => `${d.day}: ${num(d.wallets)}`)
                  .join(" · ")
              : "noch kein Tag aufgezeichnet",
          ],
          [
            "Auswahlverzerrung",
            "nur beobachtete Märkte: Wallets unbeobachteter Märkte sind unterrepräsentiert",
          ],
        ]}
      />
    </div>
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
