"use client";
import { apiNote, num, plain, short, when } from "@/lib/cockpit";
import {
  lamportsAsSol,
  walletTradesPath,
  type TradeHistory,
  type TradeVerdict,
  type WalletTradePerformance,
  type WalletTrades,
  type WalletTradeSummary,
} from "@/lib/solana";
import { useRead } from "./shell";
import { Details, Empty, Facts, Panel, Read, Table, Tag } from "./ui";

// Observed curve trades from the recorded stream journals (wallet schema v4).
// Read-only. Every figure is what the recordings show, never a verdict on a
// wallet's profitability: unknown cost bases, missing fees and incomplete
// histories are named, never filled in.

const VERDICT: Record<TradeVerdict, string> = {
  OBSERVED_ONLY: "Nur beobachtet – keine Profitabilitätsbewertung",
  INSUFFICIENT_DATA: "Unzureichende Datenbasis",
};

const HISTORY: Record<TradeHistory, string> = {
  COMPLETE_IN_OBSERVATION: "Im Beobachtungsfenster vollständig",
  INCOMPLETE:
    "Unvollständig: Verkäufe ohne beobachteten Kauf oder nicht lesbare Token-Bewegungen",
};

const GAPS: Record<string, string> = {
  SELLS_WITHOUT_OBSERVED_BUY:
    "Verkäufe ohne beobachteten Kauf: Kostenbasis unbekannt, nicht als 0 gewertet",
  OPEN_POSITIONS_NOT_VALUED: "Offene Positionen nicht bewertet",
  NON_SOL_QUOTE_NOT_VALUED: "Trades gegen andere Token nicht bewertet",
  NETWORK_FEES_NOT_OBSERVED:
    "Netzwerk-, Priority- und Tip-Gebühren nicht erfasst",
  HISTORY_BEFORE_RECORDING_UNKNOWN: "Historie vor der Aufzeichnung unbekannt",
  NETWORK_FEES_PARTIAL:
    "Netzwerkgebühren und Tips nur für angereicherte Transaktionen bekannt",
  TIPS_TO_UNRECOGNISED_SERVICES:
    "Tips an nicht erkannte Dienste bleiben unbekannt",
  TOKENS_RECEIVED_BY_TRANSFER_UNKNOWN_BASIS:
    "Token per Transfer erhalten: Kostenbasis unbekannt, nicht als 0 gewertet",
  UNSUPPORTED_TOKEN_MOVEMENTS:
    "Token-Bewegungen anderer Programme (z. B. nach Migration) nicht gelesen",
  NON_ASSOCIATED_TOKEN_ACCOUNTS_NOT_READ:
    "Nur Token-Konten mit bekanntem Trade gelesen; weitere Konten unbekannt",
};

const JOURNAL_STATUS: Record<string, string> = {
  COMPLETE: "Vollständig importiert",
  RUNNING: "Unterbrochen – wird fortgesetzt",
};

function share(value: string | null | undefined): string {
  if (value === null || value === undefined) return "unbekannt";
  const parsed = Number(value);
  return Number.isFinite(parsed)
    ? `${num(Math.round(parsed * 1000) / 10)} %`
    : "unbekannt";
}

function seconds(value: number | null | undefined): string {
  return value === null || value === undefined
    ? "unbekannt"
    : `${num(value)} s`;
}

export function TradeDataPanel() {
  const summary = useRead<WalletTradeSummary>("wallets/trades/summary");
  return (
    <Panel
      title="Trade-Aufzeichnungen: Import und Datenqualität"
      id="wallet-trades"
    >
      <Read polled={summary} what="Trade-Historie">
        {(data) =>
          data.available ? (
            <TradeSummaryBody data={data} />
          ) : (
            <Empty>
              <strong>Trade-Historie nicht verfügbar.</strong>{" "}
              {apiNote(data.reason, 160)}
            </Empty>
          )
        }
      </Read>
    </Panel>
  );
}

function TradeSummaryBody({ data }: { data: WalletTradeSummary }) {
  const imported = data.import;
  const rejects = Object.values(imported?.rejects ?? {}).reduce(
    (a, b) => a + b,
    0,
  );
  return (
    <div style={{ display: "grid", gap: 16 }} data-wallet-trades="summary">
      <p className="ck-note">
        Aufgezeichnete Kurven-Trades der von den Stream-Pilots verfolgten
        Kurven, offline aus den Journalen importiert; der Import selbst machte 0
        Provider-Aufrufe. Ergänzungen der Anreicherung zählt der
        Wallet-Controller oben. Kein vollständiges Wallet-Bild und keine
        Profitabilitätsbewertung.
      </p>
      <Facts
        items={[
          [
            "Zeitraum",
            `${when(data.first_trade_at)} bis ${when(data.last_trade_at)}`,
          ],
          ["Mints", num(data.mints)],
          [
            "Historie im Fenster vollständig",
            `${num(data.wallets_history_complete)} von ${num(data.wallets)} Wallets`,
          ],
          [
            "Verkäufe ohne beobachteten Kauf",
            `${num(data.wallets_with_sells_without_buy)} Wallets`,
          ],
          [
            "Offene Positionen",
            `${num(data.wallets_with_open_positions)} Wallets`,
          ],
          [
            "Bot-ähnlich (Median-Haltedauer ≤ 2 s, Hinweis)",
            `${num(data.wallets_bot_like)} Wallets`,
          ],
          [
            "Import",
            `${num(imported?.complete)} von ${num(imported?.journals.length)} Journalen vollständig`,
          ],
          [
            "Ausgeschlossen",
            `${num(imported?.failed_tx_excluded)} fehlgeschlagene Transaktionen · ${num(imported?.duplicates_skipped)} Duplikate · ${num(rejects)} verworfene Einträge`,
          ],
          [
            "Provider-Aufrufe des Offline-Imports",
            num(imported?.provider_calls),
          ],
        ]}
      />
      {imported ? (
        <Details summary="Import je Journal">
          <ul>
            {imported.journals.map((journal) => (
              <li key={journal.source_key}>
                {plain(journal.label, 60)}:{" "}
                {JOURNAL_STATUS[journal.status] ?? plain(journal.status, 30)},{" "}
                {num(journal.lines_done)} Zeilen,{" "}
                {num(journal.counts?.trade_events)} Trades
              </li>
            ))}
          </ul>
        </Details>
      ) : null}
    </div>
  );
}

export function WalletTradesView({ address }: { address: string }) {
  const found = useRead<WalletTrades>(walletTradesPath(address));
  return (
    <section aria-label="Trade-Historie" data-wallet-trades="detail">
      <h3>Trade-Historie und beobachtete Performance</h3>
      <Read polled={found} what="Trade-Historie">
        {(data) =>
          !data.available ? (
            <Empty>
              <strong>Trade-Historie nicht verfügbar.</strong>{" "}
              {apiNote(data.reason, 160)}
            </Empty>
          ) : !data.trades_total || !data.performance ? (
            <Empty>
              Keine aufgezeichneten Trades dieser Wallet. Das ist{" "}
              <Tag evidence="missing">Unbekannt</Tag>, keine Aussage über ihr
              Handeln.
            </Empty>
          ) : (
            <TradesBody data={data} performance={data.performance} />
          )
        }
      </Read>
    </section>
  );
}

function TradesBody({
  data,
  performance: p,
}: {
  data: WalletTrades;
  performance: WalletTradePerformance;
}) {
  return (
    <div style={{ display: "grid", gap: 12 }}>
      <p>
        <Tag evidence={p.verdict === "OBSERVED_ONLY" ? "derived" : "missing"}>
          {VERDICT[p.verdict] ?? p.verdict}
        </Tag>{" "}
        <Tag evidence={p.history === "INCOMPLETE" ? "missing" : "derived"}>
          {HISTORY[p.history] ?? p.history}
        </Tag>
        {p.bot_like ? (
          <>
            {" "}
            <Tag evidence="context">bot-ähnlich</Tag>
          </>
        ) : null}
      </p>
      <Facts
        items={[
          [
            "Beobachtete realisierte PnL",
            p.realized_observed_lamports === null ? (
              <Tag evidence="missing">
                Unbekannt: kein beobachteter Kauf zugeordnet
              </Tag>
            ) : (
              `${lamportsAsSol(p.realized_observed_lamports)} (nur zugeordnete Verkäufe)`
            ),
          ],
          [
            "Anschaffungskosten (zugeordnet)",
            lamportsAsSol(p.cost_basis_matched_lamports),
          ],
          ["Bekannte Gebühren", lamportsAsSol(p.known_fees_lamports)],
          ...(p.network_costs_known_lamports !== undefined
            ? ([
                [
                  "Netzwerkgebühren und Tips (bekannt)",
                  `${lamportsAsSol(p.network_costs_known_lamports)} · für ${num(p.tx_cost_coverage?.trades_with_known_cost)} von ${num(p.tx_cost_coverage?.trades_valued)} Trades erfasst`,
                ],
                [
                  "Transfers",
                  `${num(p.transfers_in)} Eingänge · ${num(p.transfers_out)} Ausgänge · ${num(p.unsupported_movements)} nicht unterstützte Bewegungen`,
                ],
              ] as [string, string][])
            : []),
          [
            "Positionen",
            `${num(p.positions_closed)} geschlossen · ${num(p.positions_open)} offen (Kostenbasis ${lamportsAsSol(p.open_cost_basis_lamports)}, unbewertet)`,
          ],
          [
            "Trefferquote",
            p.hit_rate === null
              ? "unbekannt"
              : `${share(p.hit_rate)} (${num(p.wins)} Gewinne / ${num(p.losses)} Verluste)`,
          ],
          [
            "Haltedauer",
            `Median ${seconds(p.hold_seconds_median)} · Maximum ${seconds(p.hold_seconds_max)}`,
          ],
          [
            "Verkäufe ohne beobachteten Kauf",
            `${num(p.sells_without_buy)} (Erlös ${lamportsAsSol(p.proceeds_unknown_basis_lamports)} mit unbekannter Kostenbasis, nicht gewertet)`,
          ],
          [
            "Datenabdeckung",
            `${share(p.matched_sell_share)} der verkauften Token einem Kauf zugeordnet`,
          ],
          [
            "Trades",
            `${num(p.trades)} in ${num(p.mints)} Mints${data.truncated ? " (gekürzt)" : ""}`,
          ],
          [
            "Beobachtungszeitraum",
            `${when(data.observed_from ?? null)} bis ${when(data.observed_to ?? null)}`,
          ],
          [
            "Letzter erfolgreicher Abruf",
            data.last_fetch_at ? when(data.last_fetch_at) : "nie angereichert",
          ],
          ...(p.tx_cost_coverage
            ? ([
                [
                  "Fehlende Gebühren",
                  `${num(p.tx_cost_coverage.trades_valued - p.tx_cost_coverage.trades_with_known_cost)} Trades ohne bekannte Netzwerkgebühr (nicht als 0 gewertet)`,
                ],
              ] as [string, string][])
            : []),
          ...(p.token_account_history
            ? ([
                [
                  "Historien-Abdeckung",
                  `${num(p.token_account_history.complete)} von ${num(p.token_account_history.mints)} Mints vollständig über ihre Token-Konten gelesen`,
                ],
              ] as [string, string][])
            : []),
        ]}
      />
      <ul className="ck-note" aria-label="Datenlücken">
        {p.gaps.map((gap) => (
          <li key={gap}>{GAPS[gap] ?? plain(gap, 60)}</li>
        ))}
      </ul>
      <p className="ck-note">{p.verdict_rule}</p>
      <Table
        caption="Letzte beobachtete Trades"
        head={[
          { text: "Zeit" },
          { text: "Seite" },
          { text: "Mint" },
          { text: "Betrag", numeric: true },
          { text: "Gebühren", numeric: true },
          { text: "Quelle" },
        ]}
      >
        {(data.trades ?? []).map((trade) => (
          <tr key={`${trade.signature}:${trade.event_index}`}>
            <td>{when(trade.event_time)}</td>
            <td>{trade.side === "BUY" ? "Kauf" : "Verkauf"}</td>
            <td className="ck-mono">{short(plain(trade.mint, 44))}</td>
            <td className="ck-num">
              {trade.quote === "SOL"
                ? lamportsAsSol(trade.quote_amount)
                : "anderer Quote-Token"}
            </td>
            <td className="ck-num">
              {trade.quote === "SOL" ? lamportsAsSol(trade.known_fees) : "–"}
            </td>
            <td>{plain(trade.source, 40)}</td>
          </tr>
        ))}
      </Table>
    </div>
  );
}
