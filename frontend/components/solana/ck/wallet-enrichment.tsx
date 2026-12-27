"use client";
import { apiNote, num, plain, short, when } from "@/lib/cockpit";
import type {
  EnrichmentMeasurement,
  EnrichmentState,
  WalletEnrichment,
} from "@/lib/solana";
import { usePoll } from "../use-poll";
import { useCockpit, useRead } from "./shell";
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
} from "./ui";

// The wallet controller: the continuous trade history enrichment (wallet
// schema v5/v6). Read-only: the controller runs on its own (approved series,
// shared budget ledger); this panel shows what it stored — state, heartbeat,
// task, queue, budget, the next resumption and the live measurement. It is
// re-read every 30 s so a silent controller never keeps looking alive.

const STATE: Record<EnrichmentState, string> = {
  STARTING: "Startet",
  RUNNING: "Läuft",
  WAITING_FOR_WORK: "Wartet auf neue Arbeit (Warteschlange leer)",
  WAITING_FOR_BUDGET: "Pausiert: Tagesbudget aufgebraucht",
  COOLDOWN: "Pausiert: Provider-Rate-Limit (Abkühlphase)",
  RECOVERING: "Pausiert: Provider oder Prüfung nicht verfügbar",
  STOPPED: "Gestoppt",
  ERROR: "Fehler: angehalten, kein automatischer Neustart",
  NOT_REPORTING: "Meldet sich nicht (Status veraltet)",
};

const REASON: Record<string, string> = {
  "BUDGET:SERIES_DAY": "Tagesgrenze der Serie erreicht",
  "BUDGET:SERIES_TOTAL": "Gesamtgrenze der Serie erreicht",
  "BUDGET:LEDGER_DAY": "Tagesgrenze des Budget-Ledgers erreicht",
  "BUDGET:CONSUMER_DAY": "Tagesanteil WALLET_INTEL im Ledger erreicht",
  "BUDGET:MONTH": "Monatsgrenze des Ledgers erreicht",
  "BUDGET:BILLING": "Grenze der Abrechnungsperiode erreicht",
  BATCH_COMPLETE: "Alle genehmigten Aufgaben erledigt",
  SERIES_CREDITS_SPENT: "Credits der Serie verbraucht",
  BILLING_PERIOD_END: "Abrechnungsperiode beendet",
  PROVIDER_RATE_LIMITED: "Provider-Rate-Limit (429)",
  PROVIDER_UNAVAILABLE: "Provider nicht erreichbar",
  STOP_REQUESTED: "Stopp angefordert",
  SERIES_REVOKED: "Serie widerrufen",
  "BUDGET:DAY_PACING": "Tagesverteilung: nicht alles direkt nach Mitternacht",
  NO_CANDIDATES: "Keine neuen Kandidaten",
  DAY_WALLET_CAP: "Tageshöchstzahl neuer Wallets erreicht",
  SERIES_WALLET_CAP: "Wallet-Grenze der Serie erreicht",
};

const BINDING: Record<string, string> = {
  SERIES_DAY: "Tagesgrenze der Serie",
  SERIES_TOTAL: "Gesamtgrenze der Serie",
  LEDGER_DAY: "Ledger-Tagesgrenze",
  CONSUMER_DAY: "WALLET_INTEL-Tagesanteil",
  MONTH: "Ledger-Monatsgrenze",
  BILLING: "Abrechnungsperiode",
};

const TX_CLASS: Record<string, string> = {
  TRADE: "Kurven-Trades",
  TRANSFER_IN: "Token-Eingänge per Transfer",
  TRANSFER_OUT: "Token-Ausgänge per Transfer",
  NO_TOKEN_CHANGE: "Ohne Token-Bewegung",
  UNSUPPORTED: "Nicht unterstützt (anderes Programm)",
  FAILED: "Fehlgeschlagen",
};

const UNREADABLE: Record<string, string> = {
  TRANSACTION_VERSION_1_NOT_YET_READ:
    "Transaktionsversion 1, noch nicht erneut gelesen",
  TRANSACTION_VERSION_ABOVE_SUPPORTED: "Transaktionsversion über 1",
  PUMP_AMM_TRADE_NOT_DECODED: "PumpSwap-AMM-Trade (nicht dekodiert)",
  TOKEN_MOVEMENT_BY_ANOTHER_PROGRAM: "Token-Bewegung eines anderen Programms",
  LOG_TRUNCATED: "Logs abgeschnitten",
  NOT_FOUND_AT_FINALIZED: "Bei finalized nicht gefunden",
  UNDECODABLE: "Nicht dekodierbar",
};

const RULES: Record<string, string> = {
  "wi-enrich-pass-v1": "Erste Regeln (nur Standard-Token-Konto, Version 0)",
  "wi-enrich-pass-v2":
    "Optimiert (Konto-Ermittlung, Version 1, Cache, faire Runden)",
};

const DISCOVERY: Record<string, string> = {
  FOUND: "Konto gefunden",
  ALREADY_READ: "Konto schon gelesen",
  NOT_ATTRIBUTABLE: "Nicht zuordenbar (Eigentümer nicht belegt)",
  NOT_FOUND: "Transaktion nicht gefunden",
  UNSUPPORTED_VERSION: "Version nicht unterstützt",
  UNDECODABLE: "Nicht dekodierbar",
};

function stateEvidence(state: EnrichmentState) {
  if (state === "RUNNING") return "measured" as const;
  if (state === "ERROR" || state === "NOT_REPORTING") return "missing" as const;
  return "context" as const;
}

function reasonText(reason: string | null | undefined): string {
  if (!reason) return "–";
  return REASON[reason] ?? plain(reason, 60);
}

function age(at: string | null | undefined): string {
  if (!at) return "unbekannt";
  const seconds = Math.round((Date.now() - new Date(at).getTime()) / 1000);
  if (!Number.isFinite(seconds)) return "unbekannt";
  if (seconds < 120) return `vor ${num(Math.max(0, seconds))} s`;
  return `vor ${num(Math.round(seconds / 60))} min`;
}

function ratio(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined) return "unbekannt";
  return num(Math.round(value * 10 ** digits) / 10 ** digits);
}

export function EnrichmentPanel() {
  const { version } = useCockpit();
  const found = usePoll<WalletEnrichment>(
    "wallets/enrichment",
    30_000,
    version,
  );
  return (
    <Panel title="Wallet-Controller" id="wallet-enrichment">
      <Read polled={found} what="Wallet-Controller">
        {(data) =>
          !data.available ? (
            <Empty>
              <strong>Controller-Status nicht verfügbar.</strong>{" "}
              {apiNote(data.reason, 160)}
            </Empty>
          ) : (
            <EnrichmentBody data={data} />
          )
        }
      </Read>
    </Panel>
  );
}

function EnrichmentBody({ data }: { data: WalletEnrichment }) {
  const c = data.controller ?? null;
  const q = data.quality;
  const credits = data.credits;
  const budget = c?.budget ?? null;
  const items = data.batch?.items ?? {};
  const open = (items.PENDING ?? 0) + (items.LISTED ?? 0);
  return (
    <div style={{ display: "grid", gap: 16 }} data-wallet-enrichment="status">
      <p>
        {c === null ? (
          <Tag evidence="pending">Kein Betrieb gestartet</Tag>
        ) : (
          <Tag evidence={stateEvidence(c.state)}>
            {STATE[c.state] ?? plain(c.state, 30)}
          </Tag>
        )}
        {c?.reason ? (
          <>
            {" "}
            {reasonText(c.reason)}{" "}
            <span className="ck-mono">({plain(c.reason, 60)})</span>
          </>
        ) : null}
        {c?.series_id ? (
          <>
            {" "}
            <span className="ck-mono ck-note">{plain(c.series_id, 60)}</span>
          </>
        ) : null}
      </p>
      <Figures>
        <Figure
          value={`${num(data.wallets_done)} / ${num(data.wallets_selected)}`}
          label="Wallets fertig bearbeitet"
          hint={`${num(data.wallets_remaining)} in der Warteschlange`}
          evidence="measured"
        />
        <Figure
          value={`${num(q?.items_done)} / ${num(q?.items_total)}`}
          label="Aufgaben (Wallet × Mint) erledigt"
          hint={`${num(open)} offen · ${num(q?.items_fully_covered)} mit vollständig abgedeckten bekannten Trades`}
          evidence="measured"
        />
        <Figure
          value={num(q?.trades_added)}
          label="Ergänzte Trades"
          hint={`${num(q?.transactions_known_skipped)} schon bekannte Transaktionen nicht erneut abgefragt`}
          evidence="measured"
        />
        <Figure
          value={num(credits?.reserved_today)}
          label="Heute reservierte Credits"
          hint={`gesamt ${num(credits?.reserved)} reserviert in ${num(credits?.requests)} Abfragen`}
          evidence="measured"
        />
      </Figures>
      <Facts
        items={[
          [
            "Lebenszeichen",
            `${when(c?.heartbeat_at ?? null)} (${age(c?.heartbeat_at)})`,
          ],
          [
            "Aktuelle Aufgabe",
            c?.current_wallet
              ? `${short(plain(c.current_wallet, 44))} · Mint ${short(plain(c.current_mint, 44))}`
              : "keine",
          ],
          ["Fenster", c?.window_id ? plain(c.window_id, 60) : "keins offen"],
          [
            "Nächste Fortsetzung",
            c?.resume_at
              ? `${when(c.resume_at)} (geplant, nicht bestätigt)`
              : "–",
          ],
          [
            "Budget",
            budget
              ? `jetzt verfügbar ${num(budget.available)} · bindend: ${BINDING[budget.binding ?? ""] ?? plain(budget.binding, 30)} · Serie heute ${num(budget.series_used_today)} / gesamt ${num(budget.series_used)}`
              : "nicht gemeldet",
          ],
          ["Letzter Fortschritt", when(data.last_progress_at ?? null)],
          [
            "Token-Konten",
            `${num(q?.token_accounts_confirmed)} bestätigt · ${num(q?.token_accounts_not_confirmed)} nicht bestätigt`,
          ],
          [
            "Nicht unterstützt",
            `${num(q?.unsupported)} Transaktionen (benannt, nicht geschätzt)`,
          ],
          [
            "Abfragen ohne Erfolg",
            `${num(credits?.not_ok)} von ${num(credits?.requests)}`,
          ],
          [
            "Isoliert",
            `${num(q?.items_failed)} fehlgeschlagene · ${num(q?.items_skipped)} übersprungene Mints`,
          ],
        ]}
      />
      <MeasurementDetails />
      {q && Object.keys(q.transactions).length ? (
        <Details summary="Gelesene Transaktionen nach Art">
          <ul>
            {Object.entries(q.transactions).map(([kind, count]) => (
              <li key={kind}>
                {TX_CLASS[kind] ?? plain(kind, 30)}: {num(count)}
              </li>
            ))}
          </ul>
        </Details>
      ) : null}
      {data.batch?.wallets.length ? (
        <Details summary="Ausgewählte Wallets und Gründe">
          {data.batches && data.batches.length > 1 ? (
            <p className="ck-note">
              {num(data.batches.length)} Batches, in Reihenfolge bearbeitet.
            </p>
          ) : null}
          <ul>
            {data.batch.wallets.map((wallet, index) => (
              // A wallet admitted again (DONE, then QUEUED) is listed twice.
              <li key={`${wallet.address}-${index}`}>
                <span className="ck-mono">
                  {short(plain(wallet.address, 44))}
                </span>
                : {wallet.reasons.map((r) => plain(r, 40)).join(", ")}
                {wallet.comparison_sample
                  ? " (Vergleichsstichprobe)"
                  : ""} – {wallet.state === "DONE" ? "fertig" : "offen"}
              </li>
            ))}
          </ul>
        </Details>
      ) : null}
      <p className="ck-note">
        Erweitert die Trade-Historien ausgewählter Wallets über ihre
        Token-Konten (nur lesende Provider-Abfragen). Credits: Reservierungen
        laut Audit der Wallet-Datenbank, jede vor dem Aufruf im gemeinsamen
        Budget-Ledger reserviert. Abgerechnete Credits nur aus
        Betreiber-Auszügen. Keine Bewertung, kein Handel.
      </p>
    </div>
  );
}

function MeasurementDetails() {
  const found = useRead<EnrichmentMeasurement>(
    "wallets/enrichment/measurement",
  );
  return (
    <Details summary="Erfolgsmessung (nur Live-Zahlen)">
      <Read polled={found} what="Erfolgsmessung">
        {(data) =>
          !data.available ? (
            <Empty>{apiNote(data.reason, 160)}</Empty>
          ) : (
            <MeasurementBody data={data} />
          )
        }
      </Read>
    </Details>
  );
}

function MeasurementBody({ data }: { data: EnrichmentMeasurement }) {
  const rules = Object.entries(data.by_pass_rules ?? {});
  const comparison = data.comparison;
  const unreadable = Object.entries(data.unreadable ?? {});
  const discoveries = Object.entries(data.accounts?.discoveries ?? {});
  return (
    <div
      style={{ display: "grid", gap: 12 }}
      data-wallet-enrichment="measurement"
    >
      {rules.length === 0 ? (
        <p className="ck-note">Noch keine Live-Durchläufe gemessen.</p>
      ) : (
        <Table
          caption="Live-Durchläufe nach Regelwerk"
          head={[
            { text: "Regelwerk" },
            { text: "Abfragen", numeric: true },
            { text: "Reserviert", numeric: true },
            { text: "Ergänzte Trades", numeric: true },
            { text: "Reserviert je Trade", numeric: true },
            { text: "Reserviert je geschlossene Lücke", numeric: true },
            { text: "Abfragen je Wallet", numeric: true },
            { text: "Ohne Erfolg", numeric: true },
            { text: "Cache-Treffer", numeric: true },
          ]}
        >
          {rules.map(([name, r]) => (
            <tr key={name}>
              <td>{RULES[name] ?? plain(name, 40)}</td>
              <td className="ck-num">{num(r.requests)}</td>
              <td className="ck-num">{num(r.reserved)}</td>
              <td className="ck-num">{num(r.trades_added)}</td>
              <td className="ck-num">{ratio(r.reserved_per_added_trade)}</td>
              <td className="ck-num">{ratio(r.reserved_per_closed_gap)}</td>
              <td className="ck-num">{ratio(r.requests_per_wallet)}</td>
              <td className="ck-num">
                {r.not_ok_share === null
                  ? "unbekannt"
                  : `${num(Math.round(r.not_ok_share * 1000) / 10)} %`}
              </td>
              <td className="ck-num">{num(r.cache_hits)}</td>
            </tr>
          ))}
        </Table>
      )}
      {comparison ? (
        <Facts
          items={[
            [
              "Vergleich (gleiche Daten)",
              `${num(comparison.wallets_compared)} angereicherte Wallets: ${num(comparison.wallets_with_improved_cost_basis)} mit besserer Kostenbasis, ${num(comparison.sells_without_buy_resolved)} Verkäufe ohne Kauf zugeordnet`,
            ],
            [
              "Ausreichende Datenbasis",
              `vorher ${num(comparison.sufficient_before)} · nachher ${num(comparison.sufficient_after)} Wallets`,
            ],
            [
              "Auswertbar",
              `vorher ${num(comparison.evaluable_before)} · nachher ${num(comparison.evaluable_after)} Wallets`,
            ],
          ]}
        />
      ) : null}
      {unreadable.length ? (
        <div>
          <h3>Nicht lesbar, nach Ursache</h3>
          <ul>
            {unreadable.map(([cause, count]) => (
              <li key={cause}>
                {UNREADABLE[cause] ?? plain(cause, 50)}: {num(count)}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      {discoveries.length ? (
        <div>
          <h3>Konto-Ermittlung aus bekannten Trades</h3>
          <ul>
            {discoveries.map(([outcome, count]) => (
              <li key={outcome}>
                {DISCOVERY[outcome] ?? plain(outcome, 40)}: {num(count)}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <p className="ck-note">
        Vorher = nur der Journal-Import, nachher = Import plus Anreicherung, auf
        denselben gespeicherten Trades. Simulationen werden hier nie gezählt;
        eine Effizienz wird nur aus diesen Zahlen behauptet.
      </p>
    </div>
  );
}
