"use client";
import { apiNote, num, plain, short, when } from "@/lib/cockpit";
import type { EnrichmentState, WalletEnrichment } from "@/lib/solana";
import { useRead } from "./shell";
import { Details, Empty, Facts, Figure, Figures, Panel, Read, Tag } from "./ui";

// The continuous trade history enrichment (wallet schema v5). Read-only: the
// controller runs on its own (approved series, shared budget ledger); this
// panel only shows what it stored — progress, the reason for a pause or a
// stop, data quality and the credits it reserved.

const STATE: Record<EnrichmentState, string> = {
  STARTING: "Startet",
  RUNNING: "Läuft",
  WAITING_FOR_BUDGET: "Pausiert: Tagesbudget aufgebraucht",
  COOLDOWN: "Pausiert: Provider-Rate-Limit (Abkühlphase)",
  RECOVERING: "Pausiert: Provider oder Prüfung nicht verfügbar",
  STOPPED: "Gestoppt",
  ERROR: "Fehler: angehalten, kein automatischer Neustart",
  NOT_REPORTING: "Meldet sich nicht (Status veraltet)",
};

const TX_CLASS: Record<string, string> = {
  TRADE: "Kurven-Trades",
  TRANSFER_IN: "Token-Eingänge per Transfer",
  TRANSFER_OUT: "Token-Ausgänge per Transfer",
  NO_TOKEN_CHANGE: "Ohne Token-Bewegung",
  UNSUPPORTED: "Nicht unterstützt (anderes Programm)",
  FAILED: "Fehlgeschlagen",
};

function stateEvidence(state: EnrichmentState) {
  if (state === "RUNNING") return "measured" as const;
  if (state === "ERROR" || state === "NOT_REPORTING") return "missing" as const;
  return "context" as const;
}

export function EnrichmentPanel() {
  const found = useRead<WalletEnrichment>("wallets/enrichment");
  return (
    <Panel title="Historien-Anreicherung" id="wallet-enrichment">
      <Read polled={found} what="Historien-Anreicherung">
        {(data) =>
          !data.available ? (
            <Empty>
              <strong>Anreicherung nicht verfügbar.</strong>{" "}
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
  return (
    <div style={{ display: "grid", gap: 16 }} data-wallet-enrichment="status">
      <p className="ck-note">
        Erweitert die Trade-Historien ausgewählter Wallets über ihre
        Token-Konten (nur lesende Provider-Abfragen, jede vorab im gemeinsamen
        Budget-Ledger reserviert). Keine Bewertung, kein Handel.
      </p>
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
            <span className="ck-mono">{plain(c.reason, 60)}</span>
          </>
        ) : null}
      </p>
      <Figures>
        <Figure
          value={num(data.wallets_done)}
          label="Wallets bearbeitet"
          hint={`von ${num(data.wallets_selected)} ausgewählten`}
          evidence="measured"
        />
        <Figure
          value={num(data.wallets_remaining)}
          label="Verbleibende Warteschlange"
          hint={`${num(data.batch?.items.PENDING ?? 0)} offene, ${num(data.batch?.items.LISTED ?? 0)} begonnene Mints`}
          evidence="measured"
        />
        <Figure
          value={num(q?.trades_added)}
          label="Ergänzte Trades"
          hint={`${num(q?.transactions_known_skipped)} schon bekannte Transaktionen nicht erneut abgefragt`}
          evidence="measured"
        />
        <Figure
          value={num(credits?.reserved)}
          label="Reservierte Credits"
          hint={`${num(credits?.requests)} Abfragen · heute ${num(credits?.reserved_today)} reserviert`}
          evidence="measured"
        />
      </Figures>
      <Facts
        items={[
          [
            "Aktuelle Analyse",
            c?.current_wallet
              ? `${short(plain(c.current_wallet, 44))} · Mint ${short(plain(c.current_mint, 44))}`
              : "keine",
          ],
          ["Fenster", c?.window_id ? plain(c.window_id, 60) : "keins offen"],
          ["Letzter Fortschritt", when(data.last_progress_at ?? null)],
          ["Letztes Lebenszeichen", when(c?.heartbeat_at ?? null)],
          ["Fortsetzung", c?.resume_at ? when(c.resume_at) : "–"],
          [
            "Token-Konten",
            `${num(q?.token_accounts_confirmed)} bestätigt · ${num(q?.token_accounts_not_confirmed)} nicht bestätigt`,
          ],
          [
            "Isoliert",
            `${num(q?.items_failed)} fehlgeschlagene · ${num(q?.items_skipped)} übersprungene Mints`,
          ],
          [
            "Nicht unterstützt",
            `${num(q?.unsupported)} Transaktionen (benannt, nicht geschätzt)`,
          ],
          [
            "Abfragen ohne Erfolg",
            `${num(credits?.not_ok)} von ${num(credits?.requests)}`,
          ],
        ]}
      />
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
          <ul>
            {data.batch.wallets.map((wallet) => (
              <li key={wallet.address}>
                <span className="ck-mono">
                  {short(plain(wallet.address, 44))}
                </span>
                : {wallet.reasons.map((r) => plain(r, 40)).join(", ")}
                {wallet.comparison_sample
                  ? " (Vergleichsstichprobe)"
                  : ""} – {plain(wallet.state, 20)}
              </li>
            ))}
          </ul>
        </Details>
      ) : null}
      <p className="ck-note">
        {credits?.basis
          ? plain(credits.basis, 240)
          : "Credits laut Audit der Wallet-Datenbank."}
      </p>
    </div>
  );
}
