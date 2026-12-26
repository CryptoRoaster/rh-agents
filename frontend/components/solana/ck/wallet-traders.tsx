"use client";
import { useState } from "react";
import { apiNote, num, plain, short, when } from "@/lib/cockpit";
import {
  lamportsAsSol,
  tradersPath,
  type EnrichmentMeasurement,
  type TraderPage,
  type TraderQuality,
  type TraderRole,
  type TraderRow,
  type TraderSort,
  type TraderStatus,
  type WalletEnrichment,
  type WalletTradeSummary,
} from "@/lib/solana";
import { useRead } from "./shell";
import { Empty, Figure, Figures, Panel, Read, Table, Tag } from "./ui";

// Key figures of the wallet memory and every observed trader address,
// searchable, filterable, sortable and paged. Read-only. The wallet register
// (creators, signers, funders) and the trader addresses of the recorded
// trades are two stores: both are named, their overlap is counted once.
// Sorting by result orders a column; it rates no wallet.

export const TRADER_PAGE = 25;

const SORT: Record<TraderSort, string> = {
  trades: "Aktivität (Anzahl)",
  activity: "Letzte Aktivität",
  pnl: "Beobachtete PnL",
  hit_rate: "Trefferquote",
  coverage: "Kostenbasis-Zuordnung",
  mints: "Mints",
  closed: "Geschlossene Positionen",
  discovered: "Zuerst empfangen",
};

const STATUS: Record<TraderStatus, string> = {
  ALL: "Alle",
  NEW: "Neu entdeckt (24 h)",
  RECURRING: "Wiederkehrend",
  IN_ANALYSIS: "In Analyse",
  PENDING: "Analyse ausstehend",
  SUFFICIENT: "Ausreichend auswertbar",
  INCOMPLETE: "Unvollständige Historie",
  BOT_LIKE: "Bot-ähnlich",
  ACTIVE: "Aktiv (Aktivität in 7 Tagen)",
  ANALYSED: "Analysiert",
  REFRESH_DUE: "Aktualisierung fällig",
};

const ANALYSIS: Record<string, string> = {
  QUEUED: "in Warteschlange",
  IN_ANALYSIS: "in Analyse",
  DONE: "analysiert",
};

function isNew(at: string | null | undefined): boolean {
  if (!at) return false;
  const seconds = (Date.now() - new Date(at).getTime()) / 1000;
  return Number.isFinite(seconds) && seconds <= 24 * 3600;
}

const QUALITY: Record<TraderQuality, string> = {
  ALL: "Alle",
  SUFFICIENT: "Ausreichende Datenbasis",
  EVALUABLE: "Auswertbar",
  INSUFFICIENT: "Unzureichende Datenbasis",
  HISTORY_COMPLETE: "Historie im Fenster vollständig",
  SELLS_WITHOUT_BUY: "Kostenbasis fehlt (Verkäufe ohne Erwerb)",
  OPEN_POSITIONS: "Mit offenen Positionen",
  ENRICHED: "Angereichert",
};

const ROLE: Record<TraderRole, string> = {
  ALL: "Alle",
  REGISTERED: "Im Wallet-Register",
  NOT_REGISTERED: "Nicht im Wallet-Register",
  BOT_LIKE: "Bot-ähnlich",
  SELECTED: "Zur Anreicherung ausgewählt",
};

function share(value: string | null | undefined): string {
  if (value === null || value === undefined) return "unbekannt";
  const parsed = Number(value);
  return Number.isFinite(parsed)
    ? `${num(Math.round(parsed * 1000) / 10)} %`
    : "unbekannt";
}

export function WalletKeyFigures() {
  const summary = useRead<WalletTradeSummary>("wallets/trades/summary");
  const enrichment = useRead<WalletEnrichment>("wallets/enrichment");
  const measured = useRead<EnrichmentMeasurement>(
    "wallets/enrichment/measurement",
  );
  const quality =
    enrichment.state === "ready" && enrichment.data.available
      ? enrichment.data.quality
      : undefined;
  const comparison =
    measured.state === "ready" && measured.data.available
      ? measured.data.comparison
      : undefined;
  return (
    <Panel title="Kennzahlen" id="wallet-key-figures">
      <Read polled={summary} what="Kennzahlen">
        {(data) =>
          !data.available ? (
            <Empty>
              <strong>Trade-Historie nicht verfügbar.</strong>{" "}
              {apiNote(data.reason, 160)}
            </Empty>
          ) : (
            <Figures>
              <Figure
                value={num(data.addresses?.registered)}
                label="Registrierte Wallets"
                hint="Wallet-Register: Ersteller, Signer, Geldgeber aus den Beobachtungen"
                evidence="measured"
              />
              <Figure
                value={num(data.addresses?.traders ?? data.wallets)}
                label="Trader-Adressen"
                hint="aus den aufgezeichneten Trades"
                evidence="measured"
              />
              <Figure
                value={num(data.addresses?.unique)}
                label="Eindeutige Adressen gesamt"
                hint={`${num(data.addresses?.overlap)} in beiden, einmal gezählt`}
                evidence="derived"
              />
              <Figure
                value={num(data.wallets_evaluable)}
                label="Auswertbar"
                hint="mindestens eine geschlossene Position mit beobachteter Kostenbasis"
                evidence="derived"
              />
              <Figure
                value={num(data.wallets_sufficient)}
                label="Ausreichende Datenbasis"
                hint="mindestens 10 geschlossene Positionen und mindestens 90 % der verkauften Token einem beobachteten Kauf zugeordnet"
                evidence={data.wallets_sufficient ? "derived" : "missing"}
              />
              <Figure
                value={
                  quality
                    ? `${num(quality.items_fully_covered)} / ${num(quality.items_total)}`
                    : "unbekannt"
                }
                label="Vollständig bearbeitete Historien"
                hint="Wallet × Mint: alle bekannten Trades in gelesenen Token-Konten"
                evidence={quality ? "measured" : "missing"}
              />
              <Figure
                value={num(data.trades)}
                label="Trades"
                hint={`${num(data.buys)} Käufe · ${num(data.sells)} Verkäufe · davon ${num(quality?.trades_added)} durch Anreicherung ergänzt`}
                evidence="measured"
              />
              <Figure
                value={
                  comparison
                    ? num(comparison.sells_without_buy_resolved)
                    : "unbekannt"
                }
                label="Geschlossene Lücken"
                hint="Verkäufe ohne Kauf, die die Anreicherung einem Kauf zuordnete"
                evidence={comparison ? "derived" : "missing"}
              />
            </Figures>
          )
        }
      </Read>
    </Panel>
  );
}

export function TraderTable({
  selected,
  onSelect,
}: {
  selected: string | null;
  onSelect: (address: string) => void;
}) {
  const [entry, setEntry] = useState("");
  const [q, setQ] = useState("");
  const [entryError, setEntryError] = useState<string | null>(null);
  const [sort, setSort] = useState<TraderSort>("trades");
  const [descending, setDescending] = useState(true);
  const [quality, setQuality] = useState<TraderQuality>("ALL");
  const [role, setRole] = useState<TraderRole>("ALL");
  const [status, setStatus] = useState<TraderStatus>("ALL");
  const [offset, setOffset] = useState(0);
  const page = useRead<TraderPage>(
    tradersPath({
      q,
      sort,
      descending,
      quality,
      role,
      status,
      offset,
      limit: TRADER_PAGE,
    }),
  );
  const search = () => {
    const value = entry.trim();
    if (value !== "" && !/^[1-9A-HJ-NP-Za-km-z]{1,44}$/.test(value)) {
      setEntryError(
        "Nur Base58-Zeichen (ohne 0, O, I und l), höchstens 44. Es wurde keine Anfrage gesendet.",
      );
      return;
    }
    setEntryError(null);
    setQ(value);
    setOffset(0);
  };
  const total = page.state === "ready" ? (page.data.total ?? 0) : 0;
  const pages = Math.max(1, Math.ceil(total / TRADER_PAGE));
  const current = Math.floor(offset / TRADER_PAGE) + 1;
  return (
    <Panel title="Trader-Wallets" id="wallet-traders">
      <div className="ck-toolbar" data-wallet-traders="toolbar">
        <label>
          Adresse suchen
          <input
            type="search"
            value={entry}
            spellCheck={false}
            autoComplete="off"
            aria-invalid={entryError !== null}
            aria-describedby={entryError ? "trader-search-error" : undefined}
            onChange={(event) => setEntry(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") search();
            }}
          />
        </label>
        <button type="button" className="ck-button" onClick={search}>
          Suchen
        </button>
        <label>
          Status
          <select
            value={status}
            onChange={(event) => {
              setStatus(event.target.value as TraderStatus);
              setOffset(0);
            }}
          >
            {(Object.keys(STATUS) as TraderStatus[]).map((key) => (
              <option key={key} value={key}>
                {STATUS[key]}
              </option>
            ))}
          </select>
        </label>
        <label>
          Rolle
          <select
            value={role}
            onChange={(event) => {
              setRole(event.target.value as TraderRole);
              setOffset(0);
            }}
          >
            {(Object.keys(ROLE) as TraderRole[]).map((key) => (
              <option key={key} value={key}>
                {ROLE[key]}
              </option>
            ))}
          </select>
        </label>
        <label>
          Datenqualität
          <select
            value={quality}
            onChange={(event) => {
              setQuality(event.target.value as TraderQuality);
              setOffset(0);
            }}
          >
            {(Object.keys(QUALITY) as TraderQuality[]).map((key) => (
              <option key={key} value={key}>
                {QUALITY[key]}
              </option>
            ))}
          </select>
        </label>
        <label>
          Sortierung
          <select
            value={sort}
            onChange={(event) => {
              setSort(event.target.value as TraderSort);
              setOffset(0);
            }}
          >
            {(Object.keys(SORT) as TraderSort[]).map((key) => (
              <option key={key} value={key}>
                {SORT[key]}
              </option>
            ))}
          </select>
        </label>
        <button
          type="button"
          className="ck-button"
          aria-pressed={descending}
          onClick={() => {
            setDescending((value) => !value);
            setOffset(0);
          }}
        >
          {descending ? "Absteigend" : "Aufsteigend"}
        </button>
      </div>
      {entryError ? (
        <p
          id="trader-search-error"
          role="alert"
          className="ck-banner"
          data-tone="error"
        >
          {entryError}
        </p>
      ) : null}
      <Read polled={page} what="Trader-Wallets">
        {(data) =>
          !data.available ? (
            <Empty>
              <strong>Trader-Wallets nicht verfügbar.</strong>{" "}
              {apiNote(data.reason, 160)}
            </Empty>
          ) : !data.rows?.length ? (
            <Empty>Keine Trader-Wallets für diese Auswahl.</Empty>
          ) : (
            <TraderRows
              rows={data.rows}
              selected={selected}
              onSelect={onSelect}
            />
          )
        }
      </Read>
      <div className="ck-toolbar" data-wallet-traders="pages">
        <button
          type="button"
          className="ck-button"
          disabled={offset === 0}
          onClick={() => setOffset((value) => Math.max(0, value - TRADER_PAGE))}
        >
          Zurück
        </button>
        <span>
          Seite {num(current)} von {num(pages)} ·{" "}
          {total === 0
            ? "0 Einträge"
            : `Einträge ${num(offset + 1)}–${num(Math.min(total, offset + TRADER_PAGE))} von ${num(total)}`}
        </span>
        <button
          type="button"
          className="ck-button"
          disabled={offset + TRADER_PAGE >= total}
          onClick={() => setOffset((value) => value + TRADER_PAGE)}
        >
          Weiter
        </button>
      </div>
      <p className="ck-note">
        Alle beobachteten Trader-Adressen. Eine Sortierung nach Ergebnis ordnet
        nur die Spalte; sie bewertet keine Wallet. Bot-ähnlich ist ein Hinweis,
        keine Identität. Unbekannte Kosten zählen nie als 0.
      </p>
    </Panel>
  );
}

function TraderRows({
  rows,
  selected,
  onSelect,
}: {
  rows: TraderRow[];
  selected: string | null;
  onSelect: (address: string) => void;
}) {
  return (
    <Table
      caption="Trader-Wallets"
      stacked
      head={[
        { text: "Wallet" },
        { text: "Trades (K/V)", numeric: true },
        { text: "Mints", numeric: true },
        { text: "Positionen (geschl./offen)", numeric: true },
        { text: "Beobachtete PnL", numeric: true },
        { text: "Trefferquote" },
        { text: "Kostenbasis zugeordnet" },
        { text: "Verkäufe ohne Kauf", numeric: true },
        { text: "Letzter Trade" },
        { text: "Datenbasis" },
      ]}
    >
      {rows.map((row) => (
        <tr
          key={row.address}
          aria-selected={row.address === selected ? true : undefined}
        >
          <td data-label="Wallet">
            <button
              type="button"
              className="ck-row-button ck-mono"
              aria-label={`Wallet ${short(row.address)} im Detail öffnen`}
              onClick={() => onSelect(row.address)}
            >
              {short(plain(row.address, 44))}
            </button>
            {row.registered ? (
              <>
                {" "}
                <Tag evidence="context">registriert</Tag>
              </>
            ) : null}
            {row.enrichment ? (
              <>
                {" "}
                <Tag evidence="context">angereichert</Tag>
              </>
            ) : null}
            {row.bot_like || row.bot_flags?.length ? (
              <>
                {" "}
                <Tag evidence="context">bot-ähnlich</Tag>
              </>
            ) : null}
            {isNew(row.first_known_at) ? (
              <>
                {" "}
                <Tag evidence="measured">neu</Tag>
              </>
            ) : null}
            {row.analysis_state && ANALYSIS[row.analysis_state] ? (
              <>
                {" "}
                <Tag evidence="context">{ANALYSIS[row.analysis_state]}</Tag>
              </>
            ) : null}
          </td>
          <td className="ck-num" data-label="Trades (K/V)">
            {num(row.trades)} ({num(row.buys)}/{num(row.sells)})
          </td>
          <td className="ck-num" data-label="Mints">
            {num(row.mints)}
          </td>
          <td className="ck-num" data-label="Positionen (geschl./offen)">
            {num(row.positions_closed)}/{num(row.positions_open)}
          </td>
          <td className="ck-num" data-label="Beobachtete PnL">
            {row.realized_observed_lamports === null
              ? "unbekannt"
              : lamportsAsSol(row.realized_observed_lamports)}
          </td>
          <td data-label="Trefferquote">
            {row.hit_rate === null
              ? "unbekannt"
              : `${share(row.hit_rate)} (n = ${num(row.closed_sample)})`}
          </td>
          <td data-label="Kostenbasis zugeordnet">
            {share(row.matched_sell_share)}
          </td>
          <td className="ck-num" data-label="Verkäufe ohne Kauf">
            {num(row.sells_without_buy)}
          </td>
          <td data-label="Letzter Trade">{when(row.last_trade_at)}</td>
          <td data-label="Datenbasis">
            <Tag
              evidence={row.verdict === "OBSERVED_ONLY" ? "derived" : "missing"}
            >
              {row.verdict === "OBSERVED_ONLY" ? "Ausreichend" : "Unzureichend"}
            </Tag>
          </td>
        </tr>
      ))}
    </Table>
  );
}
