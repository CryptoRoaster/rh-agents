"use client";
import { useState, type ReactNode } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { apiNote, duration, num, plain, short, when } from "@/lib/cockpit";
import {
  INTEL_PAGE,
  intelComparePath,
  intelRankingPath,
  isSolanaAddress,
  type IntelCompare,
  type IntelCostModel,
  type IntelDimension,
  type IntelOverview,
  type IntelRanking,
  type IntelRelations,
  type IntelRow,
  type IntelSort,
  type IntelValidation,
  type IntelView,
  type IntelWallet,
} from "@/lib/solana";
import { DEFAULTS } from "@/lib/strategy";
import { useRead } from "./shell";
import { ConspicuousGroup, WalletFinder, WalletThreads } from "./hub/linked";
import { WalletResearch } from "./strategy/wallets";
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

// Wallet intelligence: the persisted results of the local analytics run.
// Observed figures (recorded trades, FIFO) and hypothetical ones (a delayed
// follower on proven curve states) are kept apart and labelled. Opening this
// page reads tables; it never triggers a computation or a provider call.
// No value here is a trading signal or an approval.

type OverviewData = Extract<IntelOverview, { available: true }>;
type WalletData = Extract<IntelWallet, { available: true }>;

const VIEWS: Record<IntelView, string> = {
  all: "Alle analysierten Wallets",
  qualified: "Qualifiziert (alle Mindestkriterien)",
  economic: "Wirtschaftlich (netto positiv, auch ohne Top-Trade)",
  consistent: "Konsistent",
  reproducible: "Reproduzierbar (hypothetisch)",
  post_check: "Erfolgreich nach Marktprüfung",
  early: "Frühe Erfolgreiche",
  active: "Aktive Trader",
  new: "Neu entdeckt (24 h)",
  risk: "Hohes Risiko",
  groups: "Mit Gruppen-Hinweisen",
  needs_analysis: "Hoher Analysebedarf",
};

const SORTS: Record<IntelSort, string> = {
  ci_low: "Untere Intervallgrenze (konservativ)",
  net_closed: "Netto geschlossener Positionen",
  net_realized: "Realisiert gesamt",
  roi: "ROI",
  hit_rate: "Trefferquote",
  profit_factor: "Profit-Faktor",
  max_drawdown: "Max. Drawdown",
  closed: "Geschlossene Positionen",
  mints: "Profitable/geschlossene Mints",
  hold: "Haltedauer (Median)",
  entry_age: "Token-Alter beim Einstieg",
  without_top1: "Netto ohne größten Trade",
  repro_30: "Nachfolger 30 s (hypothetisch)",
  last_trade: "Letzte Aktivität",
  trades: "Trades",
};

const STATES: Record<string, string> = {
  ALL: "Alle Zustände",
  NEW: "Neu",
  PRELIMINARY: "Vorläufig",
  WATCHLIST: "Beobachtungsliste",
  DEEP_ANALYSIS: "Tiefenanalyse",
  QUALIFIED: "Qualifiziert",
  VALIDATION_PENDING: "Validierung ausstehend",
  VALIDATED: "Validiert",
  DETERIORATING: "Verschlechtert",
  INACTIVE: "Inaktiv",
  INSUFFICIENT_DATA: "Unzureichende Daten",
};

const PROFILES: Record<string, string> = {
  ALL: "Alle Profile",
  EARLY_LAUNCH: "Früher Launch-Einstieg",
  POST_CHECK_ENTRY: "Einstieg nach Marktprüfung",
  MOMENTUM: "Momentum",
  BREAKOUT: "Breakout",
  PULLBACK: "Pullback",
  SCALPING: "Scalping",
  STAGED_ENTRY: "Gestaffelter Einstieg",
  LONGER_HOLD: "Längeres Halten",
  CREATOR_RELATED: "Ersteller-nah",
  AUTOMATED_PATTERN: "Automatisiertes Muster",
};

const DIMENSIONS: Record<IntelDimension, string> = {
  PERFORMANCE: "Performance",
  CONSISTENCY: "Konsistenz",
  RISK: "Risiko",
  REPRODUCIBILITY: "Reproduzierbarkeit",
  DATA_QUALITY: "Datenqualität",
  NETWORK_RISK: "Netzwerkrisiko",
  ACTIVITY: "Aktivität",
};

const LEVEL_EVIDENCE: Record<
  string,
  "measured" | "derived" | "pending" | "missing" | "excluded" | "context"
> = {
  STRONG: "measured",
  MODERATE: "derived",
  WEAK: "pending",
  NEGATIVE: "missing",
  HIGH: "missing",
  ELEVATED: "pending",
  LOW: "measured",
  ACTIVE: "measured",
  RECENT: "derived",
  DORMANT: "excluded",
  INSUFFICIENT: "excluded",
  INSUFFICIENT_EVIDENCE: "excluded",
  UNKNOWN: "excluded",
};

const LEVELS: Record<string, string> = {
  STRONG: "stark",
  MODERATE: "mittel",
  WEAK: "schwach",
  NEGATIVE: "negativ",
  HIGH: "hoch",
  ELEVATED: "erhöht",
  LOW: "niedrig",
  ACTIVE: "aktiv",
  RECENT: "kürzlich",
  DORMANT: "ruhend",
  INSUFFICIENT: "unzureichend",
  INSUFFICIENT_EVIDENCE: "unzureichend",
  UNKNOWN: "unbekannt",
};

function level(value: string | null | undefined): ReactNode {
  const key = value ?? "UNKNOWN";
  return (
    <Tag evidence={LEVEL_EVIDENCE[key] ?? "context"}>
      {LEVELS[key] ?? plain(key, 24)}
    </Tag>
  );
}

function sol(value: string | null | undefined): string {
  if (value === null || value === undefined) return "unbekannt";
  const number = Number(value);
  if (!Number.isFinite(number)) return "unbekannt";
  return `${number.toLocaleString("de-DE", { minimumFractionDigits: 3, maximumFractionDigits: 3 })} SOL`;
}

function ratio(value: number | string | null | undefined, digits = 1): string {
  if (value === null || value === undefined) return "unbekannt";
  const number = Number(value);
  if (!Number.isFinite(number)) return "unbekannt";
  return `${(number * 100).toLocaleString("de-DE", { maximumFractionDigits: digits })} %`;
}

function factor(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "nicht berechenbar";
  return value.toLocaleString("de-DE", { maximumFractionDigits: 2 });
}

function lamports(value: unknown): number | null {
  if (value === null || value === undefined) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number / 1e9 : null;
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function list(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function text(value: unknown, max = 160): string {
  if (value === null || value === undefined) return "unbekannt";
  if (typeof value === "string") return apiNote(value, max);
  if (typeof value === "number" || typeof value === "boolean")
    return String(value);
  return apiNote(JSON.stringify(value), max);
}

function Copy({ value }: { value: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="ck-button"
      aria-label={`Adresse ${value} kopieren`}
      onClick={() => {
        void navigator.clipboard?.writeText(value).then(
          () => setDone(true),
          () => setDone(false),
        );
      }}
    >
      {done ? "Kopiert" : "Kopieren"}
    </button>
  );
}

// --- the whole area --------------------------------------------------------------------

const HOMES = [
  ["/solana/strategy-research", "Strategy Research"],
  ["/solana/market-intelligence", "Market Intelligence"],
  ["/solana/signal-intelligence", "Signal Intelligence"],
  ["/solana/intelligence", "Leitstelle"],
] as const;

export function WalletIntelligence() {
  const overview = useRead<IntelOverview>("wallets/intelligence");
  // A strategy result opens a wallet here and names the way back to its filters.
  const params = useSearchParams();
  const asked = params?.get("wallet") ?? "";
  const back = params?.get("zurueck") ?? "";
  const home = HOMES.find(([path]) => back.startsWith(path));
  const [selected, setSelected] = useState<string | null>(
    isSolanaAddress(asked) ? asked : null,
  );
  // A link to another wallet stays on this page: follow the address.
  const [followed, setFollowed] = useState(asked);
  if (followed !== asked) {
    setFollowed(asked);
    if (isSolanaAddress(asked)) setSelected(asked);
  }
  const linked = selected !== null && selected === asked;
  const detail =
    selected !== null && isSolanaAddress(selected) ? (
      <DetailPanel
        key={selected}
        address={selected}
        onClose={() => {
          setSelected(null);
          // The address goes with the panel, so the same link opens it again.
          const url = new URL(window.location.href);
          if (url.searchParams.has("wallet")) {
            url.searchParams.delete("wallet");
            window.history.replaceState(null, "", url);
          }
        }}
      />
    ) : null;
  const [compare, setCompare] = useState<string[]>([]);
  const toggle = (address: string) =>
    setCompare((current) =>
      current.includes(address)
        ? current.filter((a) => a !== address)
        : [...current, address].slice(-5),
    );
  return (
    <Read polled={overview} what="Wallet-Intelligence">
      {(data) =>
        data.available ? (
          <>
            {home ? (
              <p className="ck-note">
                <Link href={back} data-return="">
                  ← Zurück zu {home[1]}
                </Link>
              </p>
            ) : (
              <p className="ck-note">
                <Link href="/solana/strategy-research">
                  Strategieforschung: Nachahmung, Konsens und Marktmuster →
                </Link>
              </p>
            )}
            <WalletFinder onWallet={setSelected} />
            {/* What a link asked for stands first, not below the lists. */}
            {linked ? detail : null}
            {params?.get("gruppe") === "1" ? <ConspicuousGroup /> : null}
            <OverviewPanel data={data} />
            <RankingPanel
              data={data}
              selected={selected}
              onSelect={setSelected}
              compare={compare}
              onCompare={toggle}
            />
            {linked ? null : detail}
            {compare.length >= 2 ? (
              <ComparePanel
                addresses={compare}
                onClear={() => setCompare([])}
              />
            ) : null}
            <ChartsPanel data={data} />
            {params?.get("gruppe") === "1" ? null : <ConspicuousGroup />}
            <RelationsPanel onSelect={setSelected} />
            <ValidationPanel />
            <CostPanel model={data.cost_model} at={data.cost_model_at} />
          </>
        ) : (
          <Panel title="Wallet-Intelligence" id="intel">
            <Empty>
              <strong>Analyse noch nicht verfügbar.</strong>{" "}
              {apiNote(data.reason, 200)} Ohne Analyse gibt es keine Rangliste
              und keine Entwarnung.
            </Empty>
          </Panel>
        )
      }
    </Read>
  );
}

type RunView = OverviewData["operation"]["last_check"];

function runText(run: RunView): string {
  if (!run) return "noch keine";
  return `${when(run.started_at)} · ${RUN_STATES[run.state] ?? plain(run.state, 20)} · ${num(run.changed)} geändert, ${num(run.computed)} berechnet, ${num(run.failed)} Fehler · ${run.seconds ?? "?"} s`;
}

const RUN_STATES: Record<string, string> = {
  COMPLETED: "abgeschlossen",
  PARTIAL: "teilweise",
  FAILED: "fehlgeschlagen",
  RUNNING: "läuft",
};

// --- overview --------------------------------------------------------------------------

function OverviewPanel({ data }: { data: OverviewData }) {
  const f = data.figures;
  const growth = Object.keys({
    ...data.series.new_traders_by_day,
    ...data.series.trades_by_day,
  })
    .sort()
    .map((day) => ({
      day,
      traders: data.series.new_traders_by_day[day] ?? 0,
      trades: data.series.trades_by_day[day] ?? 0,
    }));
  return (
    <Panel
      title="Wallet-Intelligence: Überblick"
      id="intel"
      aside={<span className="ck-note">Regeln {plain(data.rules, 40)}</span>}
    >
      {data.stale ? (
        <div className="ck-banner" data-tone="warn" role="note">
          <strong>Analyse veraltet.</strong>
          <span>
            {plain(data.stale_rule, 120)}. Letzter Lauf:{" "}
            {when(data.last_run?.started_at)}. Die Werte unten gelten für diesen
            Stand.
          </span>
        </div>
      ) : null}
      <div className="ck-banner" role="note">
        <strong>Beobachtet, nicht beraten.</strong>
        <span>
          Ergebnisse aus aufgezeichneten Trades in den beobachteten Mints seit
          21.12.2026. Keine Portfolio-Rendite, kein Handelssignal, keine
          Freigabe.
        </span>
      </div>
      <Figures>
        <Figure
          value={num(f.registered_wallets)}
          label="Registrierte Wallets"
          evidence="measured"
        />
        <Figure
          value={num(f.traders)}
          label="Trader (Signer)"
          evidence="measured"
          hint={`Aktiv in 24 h: ${num(f.active_traders_24h)}`}
        />
        <Figure
          value={num(f.new_traders_today)}
          label="Neu heute"
          evidence="measured"
        />
        <Figure
          value={num(f.analysed)}
          label="Analysiert"
          evidence="measured"
          hint={`Veraltet: ${num(f.stale)} · Fehler: ${num(f.failed)}`}
        />
        <Figure
          value={num(f.evaluable)}
          label="Auswertbar (≥ 1 geschlossene Position)"
          evidence="measured"
        />
        <Figure
          value={num(f.fifo_sufficient)}
          label="FIFO-belegt"
          evidence="measured"
        />
        <Figure
          value={num(f.preliminary)}
          label="Vorläufig interessant"
          evidence="derived"
        />
        <Figure
          value={num(f.qualified)}
          label="Qualifiziert"
          evidence={f.qualified ? "derived" : "excluded"}
          hint="alle Mindestkriterien"
        />
        <Figure
          value={num(f.validated)}
          label="Validiert (vorwärts)"
          evidence={f.validated ? "measured" : "pending"}
        />
        <Figure
          value={num(f.trades)}
          label="Trades gesamt"
          evidence="measured"
        />
      </Figures>
      <Details summary="Was die Zahlen zählen: Begriffe und Regeln">
        <Table
          caption="Begriffe und ihre Anzahl"
          head={[
            { text: "Begriff" },
            { text: "Regel" },
            { text: "Anzahl", numeric: true },
          ]}
          stacked
        >
          {data.definitions.map((d) => (
            <tr key={d.key}>
              <td data-label="Begriff">{d.label}</td>
              <td data-label="Regel">{plain(d.rule, 200)}</td>
              <td data-label="Anzahl" className="ck-num">
                {num(d.count)}
              </td>
            </tr>
          ))}
        </Table>
      </Details>
      <Facts
        items={[
          [
            "Aktivierung",
            data.operation.enabled
              ? `aktiv seit ${when(data.operation.activated_at)}`
              : "nicht aktiv",
          ],
          ["Letzte Prüfung", runText(data.operation.last_check)],
          ["Letzte Berechnung", runText(data.operation.last_computation)],
          [
            "Ausstehend",
            `${num(data.operation.pending)} Wallets · ${num(data.operation.errors)} mit Fehler · nächste Prüfung ${data.operation.next_at ? when(data.operation.next_at) : "nicht geplant"}`,
          ],
          [
            "Discovery",
            `${Object.entries(data.discovery.markets_by_state)
              .map(([k, v]) => `${plain(k, 20)} ${num(v)}`)
              .join(
                " · ",
              )} · neuester Markt ${when(data.discovery.newest_market_at)}`,
          ],
          [
            "Beobachtungszustände",
            Object.entries(data.watch_states)
              .map(([k, v]) => `${STATES[k] ?? plain(k, 24)} ${num(v)}`)
              .join(" · "),
          ],
        ]}
      />
      {growth.length ? (
        <div
          className="ck-equity"
          role="img"
          aria-label="Neue Trader und Trades je Tag"
        >
          <ResponsiveContainer
            width="100%"
            height="100%"
            minWidth={0}
            initialDimension={{ width: 700, height: 260 }}
          >
            <BarChart
              data={growth}
              margin={{ top: 12, right: 20, bottom: 4, left: 8 }}
            >
              <CartesianGrid stroke="var(--ck-line-soft)" />
              <XAxis
                dataKey="day"
                tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
              />
              <YAxis
                tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
                width={48}
              />
              <Tooltip contentStyle={{ fontSize: 12 }} />
              <Bar
                dataKey="traders"
                name="Neue Trader"
                fill="var(--ck-accent)"
                isAnimationActive={false}
              />
              <Bar
                dataKey="trades"
                name="Trades"
                fill="var(--ck-measured)"
                isAnimationActive={false}
              />
            </BarChart>
          </ResponsiveContainer>
        </div>
      ) : (
        <Empty>Noch keine Tageswerte.</Empty>
      )}
    </Panel>
  );
}

// --- ranking ---------------------------------------------------------------------------

function RankingPanel({
  data,
  selected,
  onSelect,
  compare,
  onCompare,
}: {
  data: OverviewData;
  selected: string | null;
  onSelect: (address: string) => void;
  compare: string[];
  onCompare: (address: string) => void;
}) {
  const [view, setView] = useState<IntelView>("economic");
  const [entry, setEntry] = useState("");
  const [q, setQ] = useState("");
  const [state, setState] = useState("ALL");
  const [profile, setProfile] = useState("ALL");
  const [minClosed, setMinClosed] = useState(0);
  const [sort, setSort] = useState<IntelSort>("ci_low");
  const [order, setOrder] = useState<"asc" | "desc">("desc");
  const [offset, setOffset] = useState(0);
  const page = useRead<IntelRanking>(
    intelRankingPath({
      view,
      q,
      state,
      profile,
      minClosed,
      sort,
      order,
      offset,
    }),
  );
  const reset = () => setOffset(0);
  return (
    <Panel title="Rangliste" id="intel-ranking">
      <p className="ck-note">
        Jede Dimension steht für sich, es gibt keinen Gesamtscore. Fehlende
        Daten zählen nie positiv. Mindestkriterien für „qualifiziert“:{" "}
        {Object.entries(data.minimums)
          .map(([k, v]) => `${plain(k, 30)} ≥ ${v}`)
          .join(", ")}
        ; Mehrfachtest-Korrektur nach Benjamini-Hochberg (q = {data.fdr_q}).
      </p>
      <div
        className="ck-toolbar ck-intel-toolbar"
        role="group"
        aria-label="Filter der Rangliste"
      >
        <label>
          Ansicht
          <select
            value={view}
            onChange={(e) => {
              setView(e.target.value as IntelView);
              reset();
            }}
          >
            {Object.entries(VIEWS).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label>
          Adresse (Anfang)
          <input
            type="search"
            value={entry}
            spellCheck={false}
            autoComplete="off"
            onChange={(e) => setEntry(e.target.value.trim())}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                setQ(/^[1-9A-HJ-NP-Za-km-z]{0,44}$/.test(entry) ? entry : "");
                reset();
              }
            }}
          />
        </label>
        <button
          type="button"
          className="ck-button"
          onClick={() => {
            setQ(/^[1-9A-HJ-NP-Za-km-z]{0,44}$/.test(entry) ? entry : "");
            reset();
          }}
        >
          Suchen
        </button>
        <label>
          Zustand
          <select
            value={state}
            onChange={(e) => {
              setState(e.target.value);
              reset();
            }}
          >
            {Object.entries(STATES).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label>
          Profil
          <select
            value={profile}
            onChange={(e) => {
              setProfile(e.target.value);
              reset();
            }}
          >
            {Object.entries(PROFILES).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label>
          Mind. geschlossen
          <select
            value={minClosed}
            onChange={(e) => {
              setMinClosed(Number(e.target.value));
              reset();
            }}
          >
            {[0, 1, 5, 10, 20, 50].map((n) => (
              <option key={n} value={n}>
                {n}
              </option>
            ))}
          </select>
        </label>
        <label>
          Sortierung
          <select
            value={sort}
            onChange={(e) => {
              setSort(e.target.value as IntelSort);
              reset();
            }}
          >
            {Object.entries(SORTS).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label>
          Richtung
          <select
            value={order}
            onChange={(e) => {
              setOrder(e.target.value as "asc" | "desc");
              reset();
            }}
          >
            <option value="desc">absteigend</option>
            <option value="asc">aufsteigend</option>
          </select>
        </label>
      </div>
      <p className="ck-note">{plain(data.views[view] ?? "", 240)}</p>
      <Read polled={page} what="Rangliste">
        {(found) =>
          !found.available ? (
            <Empty>{apiNote(found.reason, 200)}</Empty>
          ) : found.rows.length === 0 ? (
            <Empty>
              <strong>Keine Wallet in dieser Ansicht.</strong>{" "}
              {found.empty_reason
                ? apiNote(found.empty_reason, 240)
                : "Filter lockern oder andere Ansicht wählen."}
            </Empty>
          ) : (
            <>
              <p className="ck-note">
                {num(found.total)} Wallets · Zeilen {num(found.offset + 1)}–
                {num(found.offset + found.rows.length)} ·{" "}
                {plain(found.ordering_rule, 200)}
              </p>
              <Table
                caption="Rangliste der Wallets"
                stacked
                head={[
                  { text: "#", numeric: true },
                  { text: "Wallet" },
                  { text: "Zustand" },
                  { text: "Profile" },
                  { text: "Geschl. Pos. / Mints", numeric: true },
                  { text: "Netto geschl.", numeric: true },
                  { text: "ohne Top-1", numeric: true },
                  { text: "90 %-Intervall", numeric: true },
                  { text: "ROI / Treffer", numeric: true },
                  { text: "Profit-F. / DD", numeric: true },
                  { text: "Halten / Alter", numeric: true },
                  { text: "Nachfolger 30 s", numeric: true },
                  { text: "Dimensionen" },
                  { text: "Aktiv" },
                  { text: "Vergleich" },
                ]}
              >
                {found.rows.map((row) => (
                  <RankRow
                    key={row.address}
                    row={row}
                    current={row.address === selected}
                    onSelect={onSelect}
                    compared={compare.includes(row.address)}
                    onCompare={onCompare}
                  />
                ))}
              </Table>
              <div className="ck-toolbar">
                <button
                  type="button"
                  className="ck-button"
                  disabled={found.offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - INTEL_PAGE))}
                >
                  Zurück
                </button>
                <button
                  type="button"
                  className="ck-button"
                  disabled={found.offset + found.rows.length >= found.total}
                  onClick={() => setOffset(offset + INTEL_PAGE)}
                >
                  Weiter
                </button>
              </div>
            </>
          )
        }
      </Read>
    </Panel>
  );
}

function RankRow({
  row,
  current,
  onSelect,
  compared,
  onCompare,
}: {
  row: IntelRow;
  current: boolean;
  onSelect: (address: string) => void;
  compared: boolean;
  onCompare: (address: string) => void;
}) {
  return (
    <tr aria-current={current ? "true" : undefined}>
      <td data-label="#" className="ck-num">
        {num(row.rank)}
      </td>
      <td data-label="Wallet">
        <button
          type="button"
          className="ck-row-button ck-mono"
          onClick={() => onSelect(row.address)}
          title={row.address}
        >
          {short(row.address)}
        </button>
      </td>
      <td data-label="Zustand">
        {STATES[row.watch_state ?? ""] ?? plain(row.watch_state, 24)}
      </td>
      <td data-label="Profile">
        {row.profiles.map((p) => PROFILES[p] ?? plain(p, 24)).join(", ") || "–"}
      </td>
      <td data-label="Geschl. Pos. / Mints" className="ck-num">
        {num(row.positions_closed)} / {num(row.closed_mints)}
      </td>
      <td data-label="Netto geschl." className="ck-num">
        {sol(row.net_closed_sol)}
      </td>
      <td data-label="ohne Top-1" className="ck-num">
        {sol(row.net_without_top1_sol)}
      </td>
      <td data-label="90 %-Intervall" className="ck-num">
        {row.ci_low_sol === null
          ? "nicht berechnet"
          : `${sol(row.ci_low_sol)} … ${sol(row.ci_high_sol)}`}
      </td>
      <td data-label="ROI / Treffer" className="ck-num">
        {ratio(row.roi)} / {ratio(row.hit_rate, 0)}
      </td>
      <td data-label="Profit-F. / DD" className="ck-num">
        {factor(row.profit_factor)} / {sol(row.max_drawdown_sol)}
      </td>
      <td data-label="Halten / Alter" className="ck-num">
        {duration(row.hold_median_seconds)} /{" "}
        {duration(row.entry_age_median_seconds)}
      </td>
      <td data-label="Nachfolger 30 s" className="ck-num">
        {row.repro_sol["30"] === null || row.repro_sol["30"] === undefined
          ? "unbekannt"
          : sol(row.repro_sol["30"])}
      </td>
      <td data-label="Dimensionen">
        <span className="ck-tags">
          {(Object.keys(DIMENSIONS) as IntelDimension[]).map((d) => (
            <span key={d} title={DIMENSIONS[d]}>
              {DIMENSIONS[d].slice(0, 4)} {level(row.levels[d])}
            </span>
          ))}
        </span>
      </td>
      <td data-label="Aktiv">{when(row.last_trade_at)}</td>
      <td data-label="Vergleich">
        <label>
          <input
            type="checkbox"
            checked={compared}
            onChange={() => onCompare(row.address)}
          />{" "}
          <span className="ck-sr">vergleichen</span>
        </label>
      </td>
    </tr>
  );
}

// --- detail ----------------------------------------------------------------------------

function DetailPanel({
  address,
  onClose,
}: {
  address: string;
  onClose: () => void;
}) {
  const found = useRead<IntelWallet>(`wallets/intelligence/wallet/${address}`);
  return (
    <Panel
      title="Wallet-Detail"
      id="intel-detail"
      aside={
        <button type="button" className="ck-button" onClick={onClose}>
          Schließen
        </button>
      }
    >
      <Read polled={found} what="Wallet-Detail">
        {(data) =>
          data.available ? (
            <>
              <WalletDetail data={data} />
              <WalletThreads address={address} />
              <section aria-labelledby="intel-research">
                <h3 id="intel-research">Strategieforschung (hypothetisch)</h3>
                <p className="ck-note">
                  <Link
                    href={`/solana/strategy-research?panel=wallet:${address}`}
                  >
                    In Strategy Research öffnen →
                  </Link>
                </p>
                <div className="sr">
                  <WalletResearch address={address} filters={DEFAULTS} />
                </div>
              </section>
            </>
          ) : (
            <Empty>{apiNote(data.reason, 200)}</Empty>
          )
        }
      </Read>
    </Panel>
  );
}

function WalletDetail({ data }: { data: WalletData }) {
  const s = data.summary;
  const metrics = record(data.detail.metrics);
  const counts = record(metrics.counts);
  const realized = record(metrics.realized);
  const risk = record(metrics.risk);
  const holding = record(metrics.holding);
  const conc = record(metrics.concentration);
  const windows = record(metrics.windows);
  const phases = record(record(metrics.phases).by_phase);
  const positions = list(metrics.positions).map(record);
  const behaviour = record(data.detail.behaviour);
  const replication = record(data.detail.replication);
  const delays = record(replication.delays);
  const dims = data.detail.dimensions ?? {};
  const qualification = record(data.detail.qualification);
  const curve = list(risk.equity_curve_lamports).map((v, i) => ({
    i: i + 1,
    sol: lamports(v) ?? 0,
  }));
  const closed = positions.filter(
    (p) => p.status === "CLOSED" && p.pnl_lamports !== null,
  );
  const scatter = closed.map((p) => ({
    hold: Number(p.hold_seconds ?? 0),
    sol: lamports(p.pnl_lamports) ?? 0,
  }));
  return (
    <>
      <div className="ck-toolbar">
        <code className="ck-intel-address">{s.address}</code>
        <Copy value={s.address} />
        <span>{STATES[s.watch_state ?? ""] ?? plain(s.watch_state, 24)}</span>
        <span className="ck-note">{plain(s.watch_reason, 200)}</span>
      </div>
      <Figures>
        <Figure
          value={sol(s.net_closed_sol)}
          label="Netto geschlossener Positionen"
          evidence="measured"
          hint="FIFO nach bekannten Gebühren"
        />
        <Figure
          value={sol(s.net_realized_sol)}
          label="Realisiert gesamt"
          evidence="measured"
          hint="inkl. Teilverkäufe offener Positionen"
        />
        <Figure
          value={`${num(s.positions_closed)} / ${num(s.positions_open)}`}
          label="Positionen geschlossen / offen"
          evidence="measured"
          hint="offene ohne Bewertung (nicht wertlos)"
        />
        <Figure
          value={ratio(s.roi)}
          label="ROI"
          evidence="derived"
          hint={plain(realized.closed_roi_basis, 120)}
        />
        <Figure
          value={ratio(s.hit_rate, 0)}
          label="Trefferquote"
          evidence="derived"
        />
        <Figure
          value={sol(s.ci_low_sol)}
          label="Untere 90 %-Grenze"
          evidence="derived"
          hint={`p = ${s.p_value ?? "–"}${s.significant ? ", signifikant nach Korrektur" : ", nicht signifikant nach Korrektur"}`}
        />
      </Figures>
      <Details summary="Dimensionen mit Berechnung, Daten, Abdeckung und Unsicherheit">
        <Table
          caption="Dimensionen"
          stacked
          head={[
            { text: "Dimension" },
            { text: "Stufe" },
            { text: "Berechnung" },
            { text: "Daten" },
            { text: "Abdeckung / Unsicherheit" },
            { text: "Fehlt" },
          ]}
        >
          {(Object.keys(DIMENSIONS) as IntelDimension[]).map((d) => {
            const item = dims[d];
            return (
              <tr key={d}>
                <td data-label="Dimension">{DIMENSIONS[d]}</td>
                <td data-label="Stufe">{level(item?.level)}</td>
                <td data-label="Berechnung">{text(item?.basis, 200)}</td>
                <td data-label="Daten">{text(item?.inputs, 200)}</td>
                <td data-label="Abdeckung / Unsicherheit">
                  {text(item?.coverage, 100)} · {text(item?.uncertainty, 100)}
                </td>
                <td data-label="Fehlt">
                  {(item?.missing ?? []).map((m) => plain(m, 60)).join(", ") ||
                    "–"}
                </td>
              </tr>
            );
          })}
        </Table>
        <p className="ck-note">
          Stand der Berechnung: {when(s.computed_at)}. Qualifikationsprüfung:{" "}
          {text(qualification.checks, 300)}
        </p>
      </Details>
      <h3>Beobachtete Performance</h3>
      <Facts
        items={[
          [
            "Trades / Käufe / Verkäufe",
            `${num(Number(counts.trades ?? s.trades))} / ${num(Number(counts.buys))} / ${num(Number(counts.sells))}`,
          ],
          [
            "Mints / unvollständige Positionen",
            `${num(s.mints)} / ${num(Number(counts.unknown_basis ?? 0))} ohne Kostenbasis, ${num(Number(counts.transferred_out ?? 0))} abgegeben`,
          ],
          [
            "Ø Gewinn / Ø Verlust",
            `${sol(String(lamports(realized.average_win_lamports) ?? ""))} / ${sol(String(lamports(realized.average_loss_lamports) ?? ""))}`,
          ],
          [
            "Median je Position / Erwartungswert",
            `${sol(String(lamports(realized.median_position_lamports) ?? ""))} / ${sol(String(lamports(realized.expectancy_lamports) ?? ""))}`,
          ],
          ["Profit-Faktor", factor(s.profit_factor)],
          [
            "Max. Drawdown / Serien",
            `${sol(s.max_drawdown_sol)} · längste Gewinnserie ${num(Number(risk.longest_win_streak))}, Verlustserie ${num(Number(risk.longest_loss_streak))}`,
          ],
          [
            "Haltedauer (Median, P25–P75)",
            `${duration(Number(holding.median_seconds))} (${duration(Number(holding.p25_seconds))}–${duration(Number(holding.p75_seconds))})`,
          ],
          [
            "Konzentration",
            `Top-1 ${ratio(conc.top1_share_of_net as string)} · Top-3 ${ratio(conc.top3_share_of_net as string)} · ohne Top-3 ${sol(String(lamports(conc.net_without_top3_lamports) ?? ""))} · profitable Mints ${num(Number(conc.profitable_mints))} · Tage ${num(Number(conc.close_days))}`,
          ],
          [
            "Unrealisiert",
            "nicht bewertet: kein belegter ausführbarer Preis (offene Positionen zum Einstand, nicht wertlos)",
          ],
        ]}
      />
      {curve.length > 1 ? (
        <div
          className="ck-equity"
          role="img"
          aria-label="Kumuliertes Netto der geschlossenen Positionen"
        >
          <ResponsiveContainer
            width="100%"
            height="100%"
            minWidth={0}
            initialDimension={{ width: 700, height: 260 }}
          >
            <LineChart
              data={curve}
              margin={{ top: 12, right: 20, bottom: 4, left: 8 }}
            >
              <CartesianGrid stroke="var(--ck-line-soft)" />
              <XAxis
                dataKey="i"
                tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
              />
              <YAxis
                tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
                width={56}
                tickFormatter={(v: number) => v.toFixed(2)}
              />
              <Tooltip
                formatter={(v) => [`${Number(v).toFixed(4)} SOL`, "kumuliert"]}
                contentStyle={{ fontSize: 12 }}
              />
              <Line
                dataKey="sol"
                type="stepAfter"
                stroke="var(--ck-measured)"
                dot={false}
                strokeWidth={2}
                isAnimationActive={false}
              />
            </LineChart>
          </ResponsiveContainer>
        </div>
      ) : null}
      <Details summary="Zeitfenster mit tatsächlicher Abdeckung">
        <Table
          caption="Zeitfenster"
          stacked
          head={[
            { text: "Fenster" },
            { text: "Geschlossen", numeric: true },
            { text: "Netto", numeric: true },
            { text: "Treffer", numeric: true },
            { text: "Abdeckung" },
          ]}
        >
          {["24h", "7d", "30d", "90d", "all"].map((w) => {
            const item = record(windows[w]);
            return (
              <tr key={w}>
                <td data-label="Fenster">{w}</td>
                <td data-label="Geschlossen" className="ck-num">
                  {num(Number(item.closed_positions ?? 0))}
                </td>
                <td data-label="Netto" className="ck-num">
                  {sol(item.net_sol as string | null)}
                </td>
                <td data-label="Treffer" className="ck-num">
                  {ratio(item.hit_rate as string | null, 0)}
                </td>
                <td data-label="Abdeckung">
                  {plain(item.coverage, 20)}{" "}
                  {item.covered_share !== undefined
                    ? `(${ratio(item.covered_share as number, 0)})`
                    : ""}
                </td>
              </tr>
            );
          })}
        </Table>
      </Details>
      <Details summary="Marktphasen">
        <Table
          caption="Marktphasen"
          stacked
          head={[
            { text: "Phase" },
            { text: "Geschlossen", numeric: true },
            { text: "Netto", numeric: true },
            { text: "Treffer", numeric: true },
          ]}
        >
          {Object.entries(phases).map(([phase, value]) => {
            const item = record(value);
            return (
              <tr key={phase}>
                <td data-label="Phase">{plain(phase, 24)}</td>
                <td data-label="Geschlossen" className="ck-num">
                  {num(Number(item.closed))}
                </td>
                <td data-label="Netto" className="ck-num">
                  {sol(String(lamports(item.net_lamports) ?? ""))}
                </td>
                <td data-label="Treffer" className="ck-num">
                  {ratio(item.hit_rate as string, 0)}
                </td>
              </tr>
            );
          })}
        </Table>
      </Details>
      <Details summary="Verhalten und Profile (belegt)">
        <ul className="ck-plain-list">
          {list(behaviour.profiles).map((p) => {
            const item = record(p);
            const ev = record(item.evidence);
            return (
              <li key={String(item.profile)}>
                <Tag evidence="measured">
                  {PROFILES[String(item.profile)] ?? plain(item.profile, 24)}
                </Tag>{" "}
                {plain(item.rule, 160)} · {num(Number(ev.count))} von{" "}
                {num(Number(ev.of))}
              </li>
            );
          })}
          {list(behaviour.profiles).length === 0 ? (
            <li>
              Kein Profil belegt (mind.{" "}
              {num(Number(behaviour.min_entries ?? 5))} Einstiege je Regel).
            </li>
          ) : null}
        </ul>
        <p className="ck-note">
          Median Token-Alter beim Einstieg:{" "}
          {duration(Number(behaviour.median_token_age_seconds ?? NaN))} · Anteil
          nach Marktprüfung (≥ 120 s):{" "}
          {ratio(behaviour.post_check_share as number | null)}
        </p>
      </Details>
      {scatter.length ? (
        <div
          className="ck-equity"
          role="img"
          aria-label="Haltedauer gegen Ergebnis je Position"
        >
          <ResponsiveContainer
            width="100%"
            height="100%"
            minWidth={0}
            initialDimension={{ width: 700, height: 260 }}
          >
            <ScatterChart margin={{ top: 12, right: 20, bottom: 4, left: 8 }}>
              <CartesianGrid stroke="var(--ck-line-soft)" />
              <XAxis
                dataKey="hold"
                type="number"
                name="Haltedauer (s)"
                scale="log"
                domain={[1, "auto"]}
                allowDataOverflow
                tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
              />
              <YAxis
                dataKey="sol"
                type="number"
                name="Ergebnis (SOL)"
                width={56}
                tick={{ fill: "var(--ck-muted)", fontSize: 12 }}
              />
              <Tooltip contentStyle={{ fontSize: 12 }} />
              <Scatter
                data={scatter.map((p) => ({ ...p, hold: Math.max(1, p.hold) }))}
                fill="var(--ck-accent)"
                isAnimationActive={false}
              />
            </ScatterChart>
          </ResponsiveContainer>
        </div>
      ) : null}
      <h3>Hypothetischer Nachfolger (nicht beobachtet)</h3>
      <div className="ck-banner" data-tone="warn" role="note">
        <strong>Hypothetisch.</strong>
        <span>
          Einstieg und Ausstieg mit Verzögerung ab Verfügbarkeit der
          Information, nur auf belegten Kurvenzuständen; geschätzte
          Netzwerkgebühr. Getrennt vom beobachteten Ergebnis. Unbekannte
          Zwischenpreise werden nicht angenommen.
        </span>
      </div>
      <Table
        caption="Verzögerungen"
        stacked
        head={[
          { text: "Verzögerung" },
          { text: "Status" },
          { text: "Bewertet / geschlossen", numeric: true },
          { text: "Nachfolger 0,1 SOL", numeric: true },
          { text: "Wallet gleiche Pos.", numeric: true },
          { text: "Unbewertet, Gründe" },
        ]}
      >
        {Object.entries(delays).map(([delay, value]) => {
          const item = record(value);
          const size = record(record(item.by_size)["0.100000000"]);
          return (
            <tr key={delay}>
              <td data-label="Verzögerung">{delay} s</td>
              <td data-label="Status">
                {item.status === "EVALUATED" ? (
                  <Tag evidence="derived">bewertet</Tag>
                ) : (
                  <Tag evidence="excluded">unbekannt</Tag>
                )}
              </td>
              <td data-label="Bewertet / geschlossen" className="ck-num">
                {num(Number(item.priced_positions ?? 0))} /{" "}
                {num(Number(item.closed_curve_positions ?? 0))}
              </td>
              <td data-label="Nachfolger 0,1 SOL" className="ck-num">
                {sol(size.net_sol as string | null)}
              </td>
              <td data-label="Wallet gleiche Pos." className="ck-num">
                {sol(
                  String(
                    lamports(size.wallet_net_same_positions_lamports) ?? "",
                  ),
                )}
              </td>
              <td data-label="Unbewertet, Gründe">
                {Object.entries(record(item.unpriced_reasons))
                  .map(([k, v]) => `${plain(k, 40)} ${num(Number(v))}`)
                  .join(", ") || "–"}
              </td>
            </tr>
          );
        })}
      </Table>
      <Details summary={`Positionen (${num(positions.length)} gezeigt)`}>
        <Table
          caption="Positionen"
          stacked
          head={[
            { text: "Mint" },
            { text: "Status" },
            { text: "Eröffnet" },
            { text: "Haltedauer", numeric: true },
            { text: "K/V", numeric: true },
            { text: "Ergebnis", numeric: true },
            { text: "Phase" },
          ]}
        >
          {positions.slice(0, 100).map((p, i) => (
            <tr key={`${String(p.mint)}-${i}`}>
              <td data-label="Mint" title={String(p.mint)}>
                {short(String(p.mint))}
              </td>
              <td data-label="Status">{plain(p.status, 20)}</td>
              <td data-label="Eröffnet">{when(p.opened_at as string)}</td>
              <td data-label="Haltedauer" className="ck-num">
                {duration(p.hold_seconds as number | null)}
              </td>
              <td data-label="K/V" className="ck-num">
                {num(Number(p.buys))}/{num(Number(p.sells))}
              </td>
              <td data-label="Ergebnis" className="ck-num">
                {p.pnl_lamports === null
                  ? "offen / unbekannt"
                  : sol(String(lamports(p.pnl_lamports)))}
              </td>
              <td data-label="Phase">{plain(p.phase, 20)}</td>
            </tr>
          ))}
        </Table>
      </Details>
      <Details summary={`Beziehungs-Hinweise (${num(data.relations.length)})`}>
        <ul className="ck-plain-list">
          {data.relations.map((h) => (
            <li key={h.hint_key}>
              <Tag
                evidence={
                  h.category === "MEASURED"
                    ? "measured"
                    : h.category === "STATISTICAL"
                      ? "derived"
                      : "pending"
                }
              >
                {plain(h.category, 20)}
              </Tag>{" "}
              {plain(h.kind, 30)} · {num(h.members.length)} Wallets ·
              Gegenargument: {plain(h.counter, 300)}
            </li>
          ))}
          {data.relations.length === 0 ? (
            <li>
              Keine Hinweise (das ist keine Entwarnung: Funding nicht
              vollständig analysiert).
            </li>
          ) : null}
        </ul>
      </Details>
      <Details summary="Fehlende Informationen">
        <ul className="ck-plain-list">
          {data.missing_information.map((m) => (
            <li key={m}>{plain(m, 120)}</li>
          ))}
        </ul>
      </Details>
      <Details
        summary={`Verlauf (${num(data.history.length)}) und Snapshots (${num(data.snapshots.length)})`}
      >
        <ul className="ck-plain-list">
          {data.history.map((h, i) => (
            <li key={i}>
              {when(h.at)}: {STATES[h.from ?? ""] ?? "–"} →{" "}
              {STATES[h.to] ?? plain(h.to, 24)} · {plain(h.reason, 200)}
            </li>
          ))}
          {data.snapshots.map((snap) => (
            <li key={`${snap.snapshot_id}${snap.group}`}>
              Snapshot {when(snap.taken_at)} · Gruppe {plain(snap.group, 20)} ·
              Rang {num(snap.rank)} {snap.exploratory ? "(explorativ)" : ""}
            </li>
          ))}
        </ul>
      </Details>
    </>
  );
}

// --- compare ---------------------------------------------------------------------------

function ComparePanel({
  addresses,
  onClear,
}: {
  addresses: string[];
  onClear: () => void;
}) {
  const found = useRead<IntelCompare>(intelComparePath(addresses));
  const fields: [string, (r: IntelRow) => ReactNode][] = [
    ["Zustand", (r) => STATES[r.watch_state ?? ""] ?? plain(r.watch_state, 24)],
    [
      "Geschlossen / Mints",
      (r) => `${num(r.positions_closed)} / ${num(r.closed_mints)}`,
    ],
    ["Netto geschlossen", (r) => sol(r.net_closed_sol)],
    ["ohne Top-1", (r) => sol(r.net_without_top1_sol)],
    ["90 %-Untergrenze", (r) => sol(r.ci_low_sol)],
    ["ROI", (r) => ratio(r.roi)],
    ["Trefferquote", (r) => ratio(r.hit_rate, 0)],
    ["Max. Drawdown", (r) => sol(r.max_drawdown_sol)],
    ["Haltedauer", (r) => duration(r.hold_median_seconds)],
    ["Nachfolger 30 s (hyp.)", (r) => sol(r.repro_sol["30"])],
    ...(Object.keys(DIMENSIONS) as IntelDimension[]).map(
      (d) =>
        [DIMENSIONS[d], (r: IntelRow) => level(r.levels[d])] as [
          string,
          (r: IntelRow) => ReactNode,
        ],
    ),
  ];
  return (
    <Panel
      title="Vergleich"
      id="intel-compare"
      aside={
        <button type="button" className="ck-button" onClick={onClear}>
          Leeren
        </button>
      }
    >
      <Read polled={found} what="Vergleich">
        {(data) =>
          !data.available ? (
            <Empty>{apiNote(data.reason, 200)}</Empty>
          ) : (
            <Table
              caption="Vergleich"
              head={[
                { text: "Kennzahl" },
                ...data.rows.map((r) => ({ text: short(r.address) })),
              ]}
            >
              {fields.map(([name, get]) => (
                <tr key={name}>
                  <th scope="row">{name}</th>
                  {data.rows.map((r) => (
                    <td key={r.address}>{get(r)}</td>
                  ))}
                </tr>
              ))}
            </Table>
          )
        }
      </Read>
    </Panel>
  );
}

// --- charts ----------------------------------------------------------------------------

function ChartsPanel({ data }: { data: OverviewData }) {
  const points = data.scatter
    .map((p) => ({
      net: Number(p.net_closed_sol),
      dd: Number(p.max_drawdown_sol),
      hold: Math.max(1, p.hold_median_seconds ?? 0),
      age: p.entry_age_median_seconds,
      closed: p.closed,
    }))
    .filter((p) => Number.isFinite(p.net));
  const buckets = new Map<number, number>();
  for (const p of points) {
    const key = Math.max(-5, Math.min(5, Math.round(p.net * 2) / 2));
    buckets.set(key, (buckets.get(key) ?? 0) + 1);
  }
  const histogram = [...buckets.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([bucket, count]) => ({ bucket, count }));
  const delays = Object.entries(data.aggregates?.delays ?? {}).map(
    ([d, v]) => ({
      delay: Number(d),
      follower: v.follower_net_lamports / 1e9,
      wallet: v.wallet_net_same_positions_lamports / 1e9,
      priced: v.priced_positions,
    }),
  );
  const age = points
    .filter((p) => p.age !== null && p.age !== undefined)
    .map((p) => ({ age: Math.max(1, Number(p.age)), net: p.net }));
  const chart = (label: string, child: ReactNode) => (
    <figure style={{ margin: 0 }}>
      <figcaption className="ck-note">{label}</figcaption>
      <div className="ck-equity" role="img" aria-label={label}>
        <ResponsiveContainer
          width="100%"
          height="100%"
          minWidth={0}
          initialDimension={{ width: 700, height: 260 }}
        >
          {child as React.ReactElement}
        </ResponsiveContainer>
      </div>
    </figure>
  );
  const axis = { tick: { fill: "var(--ck-muted)", fontSize: 12 } };
  return (
    <Panel title="Verteilungen und Zusammenhänge" id="intel-charts">
      <p className="ck-note">
        Wallets mit mindestens drei geschlossenen Positionen (bis{" "}
        {num(data.scatter.length)}). Beobachtet, außer der Verzögerungskurve
        (hypothetisch).
      </p>
      {points.length === 0 ? (
        <Empty>Noch keine Wallet mit genug geschlossenen Positionen.</Empty>
      ) : (
        <div className="ck-limits">
          {chart(
            "Verteilung: Netto geschlossener Positionen (SOL, gekappt bei ±5)",
            <BarChart data={histogram}>
              <CartesianGrid stroke="var(--ck-line-soft)" />
              <XAxis dataKey="bucket" {...axis} />
              <YAxis {...axis} width={40} />
              <Tooltip contentStyle={{ fontSize: 12 }} />
              <Bar
                dataKey="count"
                name="Wallets"
                fill="var(--ck-accent)"
                isAnimationActive={false}
              />
            </BarChart>,
          )}
          {chart(
            "Risiko gegen Ergebnis: max. Drawdown gegen Netto (SOL)",
            <ScatterChart>
              <CartesianGrid stroke="var(--ck-line-soft)" />
              <XAxis dataKey="dd" type="number" name="Drawdown" {...axis} />
              <YAxis
                dataKey="net"
                type="number"
                name="Netto"
                {...axis}
                width={48}
              />
              <Tooltip contentStyle={{ fontSize: 12 }} />
              <Scatter
                data={points}
                fill="var(--ck-derived)"
                isAnimationActive={false}
              />
            </ScatterChart>,
          )}
          {chart(
            "Haltedauer (Median, s, log) gegen Netto (SOL)",
            <ScatterChart>
              <CartesianGrid stroke="var(--ck-line-soft)" />
              <XAxis
                dataKey="hold"
                type="number"
                scale="log"
                domain={[1, "auto"]}
                allowDataOverflow
                name="Haltedauer"
                {...axis}
              />
              <YAxis
                dataKey="net"
                type="number"
                name="Netto"
                {...axis}
                width={48}
              />
              <Tooltip contentStyle={{ fontSize: 12 }} />
              <Scatter
                data={points}
                fill="var(--ck-measured)"
                isAnimationActive={false}
              />
            </ScatterChart>,
          )}
          {age.length
            ? chart(
                "Token-Alter beim Einstieg (Median, s, log) gegen Netto (SOL)",
                <ScatterChart>
                  <CartesianGrid stroke="var(--ck-line-soft)" />
                  <XAxis
                    dataKey="age"
                    type="number"
                    scale="log"
                    domain={[1, "auto"]}
                    allowDataOverflow
                    name="Alter"
                    {...axis}
                  />
                  <YAxis
                    dataKey="net"
                    type="number"
                    name="Netto"
                    {...axis}
                    width={48}
                  />
                  <Tooltip contentStyle={{ fontSize: 12 }} />
                  <Scatter
                    data={age}
                    fill="var(--ck-pending)"
                    isAnimationActive={false}
                  />
                </ScatterChart>,
              )
            : null}
          {delays.length
            ? chart(
                "Hypothetisch: Nachfolger 0,1 SOL je Verzögerung (Summe SOL) gegen Wallet auf denselben Positionen",
                <LineChart data={delays}>
                  <CartesianGrid stroke="var(--ck-line-soft)" />
                  <XAxis dataKey="delay" {...axis} />
                  <YAxis {...axis} width={48} />
                  <Tooltip contentStyle={{ fontSize: 12 }} />
                  <Line
                    dataKey="follower"
                    name="Nachfolger (hyp.)"
                    stroke="var(--ck-pending)"
                    isAnimationActive={false}
                  />
                  <Line
                    dataKey="wallet"
                    name="Wallet (beob.)"
                    stroke="var(--ck-measured)"
                    isAnimationActive={false}
                  />
                </LineChart>,
              )
            : null}
        </div>
      )}
    </Panel>
  );
}

// --- relations -------------------------------------------------------------------------

function RelationsPanel({ onSelect }: { onSelect: (address: string) => void }) {
  const found = useRead<IntelRelations>("wallets/intelligence/relations");
  return (
    <Panel title="Beziehungs-Hinweise" id="intel-relations">
      <p className="ck-note">
        Hinweise mit Quelle und Gegenargument: gemessen, statistisch oder
        Hypothese. Gemeinsames Funding ist kein Beweis; Infrastruktur (Dienste,
        große Verteiler) ist ausgeschlossen. Keine Aussage über Personen oder
        Kontrolle.
      </p>
      <Read polled={found} what="Beziehungs-Hinweise">
        {(data) =>
          !data.available ? (
            <Empty>{apiNote(data.reason, 200)}</Empty>
          ) : data.hints.length === 0 ? (
            <Empty>Keine aktuellen Hinweise. Das ist keine Entwarnung.</Empty>
          ) : (
            <>
              <RelationGraph
                nodes={data.nodes.map((n) => n.address)}
                edges={data.edges}
                onSelect={onSelect}
              />
              <Table
                caption="Hinweise"
                stacked
                head={[
                  { text: "Art" },
                  { text: "Kategorie" },
                  { text: "Wallets" },
                  { text: "Stärke", numeric: true },
                  { text: "Gegenargument" },
                ]}
              >
                {data.hints.map((h) => (
                  <tr key={h.hint_key}>
                    <td data-label="Art">{plain(h.kind, 30)}</td>
                    <td data-label="Kategorie">{plain(h.category, 20)}</td>
                    <td data-label="Wallets">
                      <span className="ck-tags">
                        {h.members.slice(0, 6).map((m) => (
                          <button
                            key={m}
                            type="button"
                            className="ck-row-button ck-mono"
                            onClick={() => onSelect(m)}
                            title={m}
                          >
                            {short(m)}{" "}
                          </button>
                        ))}
                        {h.members.length > 6 ? `+${h.members.length - 6}` : ""}
                      </span>
                    </td>
                    <td data-label="Stärke" className="ck-num">
                      {h.strength ?? "–"}
                    </td>
                    <td data-label="Gegenargument">{plain(h.counter, 300)}</td>
                  </tr>
                ))}
              </Table>
            </>
          )
        }
      </Read>
    </Panel>
  );
}

function RelationGraph({
  nodes,
  edges,
  onSelect,
}: {
  nodes: string[];
  edges: { source: string; target: string; category: string }[];
  onSelect: (address: string) => void;
}) {
  const shown = nodes.slice(0, 60);
  const size = 320;
  const r = size / 2 - 24;
  const at = new Map(
    shown.map((n, i) => {
      const a = (2 * Math.PI * i) / Math.max(1, shown.length);
      return [
        n,
        { x: size / 2 + r * Math.cos(a), y: size / 2 + r * Math.sin(a) },
      ];
    }),
  );
  return (
    <svg
      viewBox={`0 0 ${size} ${size}`}
      style={{ width: "100%", maxWidth: 420, height: "auto" }}
      role="img"
      aria-label="Beziehungsgraph der Hinweise (Kreisanordnung, keine Distanzbedeutung)"
    >
      {edges.map((e, i) => {
        const a = at.get(e.source);
        const b = at.get(e.target);
        if (!a || !b) return null;
        return (
          <line
            key={i}
            x1={a.x}
            y1={a.y}
            x2={b.x}
            y2={b.y}
            stroke={
              e.category === "MEASURED"
                ? "var(--ck-measured)"
                : "var(--ck-pending)"
            }
            strokeWidth={1}
            strokeDasharray={e.category === "MEASURED" ? undefined : "3 3"}
          />
        );
      })}
      {shown.map((n) => {
        const p = at.get(n)!;
        return (
          <circle
            key={n}
            cx={p.x}
            cy={p.y}
            r={5}
            fill="var(--ck-accent)"
            onClick={() => onSelect(n)}
            style={{ cursor: "pointer" }}
          >
            <title>{n}</title>
          </circle>
        );
      })}
    </svg>
  );
}

// --- validation ------------------------------------------------------------------------

function ValidationPanel() {
  const found = useRead<IntelValidation>("wallets/intelligence/validation");
  return (
    <Panel title="Zeitunabhängige Validierung" id="intel-validation">
      <Read polled={found} what="Validierung">
        {(data) =>
          !data.available ? (
            <Empty>{apiNote(data.reason, 200)}</Empty>
          ) : (
            <>
              <p className="ck-note">
                {plain(data.rules.independence, 300)}{" "}
                {plain(data.rules.exploratory_note, 300)} Horizonte:{" "}
                {data.rules.horizons_hours.map((h) => `${h} h`).join(", ")};
                keine Verkürzung.
              </p>
              {data.snapshots.length === 0 ? (
                <Empty>Noch kein Snapshot.</Empty>
              ) : (
                <Table
                  caption="Snapshots"
                  stacked
                  head={[
                    { text: "Snapshot" },
                    { text: "Art" },
                    { text: "Gruppen" },
                    ...data.rules.horizons_hours.map((h) => ({
                      text: `${h} h`,
                    })),
                  ]}
                >
                  {data.snapshots.map((s) => (
                    <tr key={s.snapshot_id}>
                      <td data-label="Snapshot">
                        {when(s.taken_at)} · Datenstand {when(s.data_cutoff)}
                      </td>
                      <td data-label="Art">
                        {s.exploratory
                          ? "explorativ (keine qualifizierten Wallets)"
                          : "Top-Gruppe"}
                      </td>
                      <td data-label="Gruppen">{text(s.counts, 160)}</td>
                      {s.horizons.map((h) => (
                        <td
                          key={h.horizon_hours}
                          data-label={`${h.horizon_hours} h`}
                        >
                          {h.status === "VALIDATION_PENDING" ? (
                            <Tag evidence="pending">
                              fällig {when(h.due_at)}
                            </Tag>
                          ) : (
                            <>
                              <Tag evidence="measured">
                                {plain(h.status, 30)}
                              </Tag>{" "}
                              {text(h.comparison, 200)}
                            </>
                          )}
                        </td>
                      ))}
                    </tr>
                  ))}
                </Table>
              )}
              <p className="ck-note">
                Validiert: {num(data.validated.length)} · Regel:{" "}
                {plain(data.validated_rule, 300)}
              </p>
            </>
          )
        }
      </Read>
    </Panel>
  );
}

// --- costs -----------------------------------------------------------------------------

function CostPanel({
  model,
  at,
}: {
  model: IntelCostModel | null;
  at: string | null;
}) {
  return (
    <Panel title="Kostenmodell Helius" id="intel-costs">
      {model === null ? (
        <Empty>Noch nicht berechnet (analyticsctl cost-model).</Empty>
      ) : (
        <>
          <p className="ck-note">
            Stand {when(at)}. In Kraft: {plain(model.in_force.version, 40)} (
            {plain(model.in_force.basis, 160)}). Vorschlag:{" "}
            {plain(model.proposal.version, 60)}, nicht aktiv.{" "}
            {plain(model.decision, 400)}
          </p>
          <Table
            caption="Evidenz je Methode"
            stacked
            head={[
              { text: "Methode" },
              { text: "Dokumentiert" },
              { text: "Worst Case" },
              { text: "Art" },
              { text: "Status" },
              { text: "Reserviert jetzt / Vorschlag", numeric: true },
            ]}
          >
            {Object.entries(model.evidence).map(([method, e]) => (
              <tr key={method}>
                <td data-label="Methode">{method}</td>
                <td data-label="Dokumentiert">{String(e.documented)}</td>
                <td data-label="Worst Case">{String(e.worst_case)}</td>
                <td data-label="Art">{plain(e.kind, 30)}</td>
                <td data-label="Status">{plain(e.status, 30)}</td>
                <td
                  data-label="Reserviert jetzt / Vorschlag"
                  className="ck-num"
                >
                  {model.in_force.reserved[method] ?? "–"} /{" "}
                  {model.proposal.reserved[method] ?? "–"}
                </td>
              </tr>
            ))}
          </Table>
          {model.projections?.length ? (
            <Table
              caption="Projektion"
              stacked
              head={[
                { text: "Modell" },
                { text: "Tagesbudget", numeric: true },
                { text: "Reserviert je Item", numeric: true },
                { text: "Items/Tag", numeric: true },
                { text: "Wallets/Tag", numeric: true },
                { text: "je auswertbare Wallet", numeric: true },
                { text: "Warteschlange (Tage)", numeric: true },
                { text: "Freigabe nötig" },
              ]}
            >
              {model.projections.map((p) => (
                <tr key={`${p.model}-${p.day_credits_reserved}`}>
                  <td data-label="Modell">
                    {plain(p.model, 40)}
                    {p.worst_case_guard_applied ? " (Worst-Case-Grenze)" : ""}
                  </td>
                  <td data-label="Tagesbudget" className="ck-num">
                    {num(p.day_credits_reserved)}
                  </td>
                  <td data-label="Reserviert je Item" className="ck-num">
                    {num(p.reserved_per_item)}
                  </td>
                  <td data-label="Items/Tag" className="ck-num">
                    {num(p.items_per_day)}
                  </td>
                  <td data-label="Wallets/Tag" className="ck-num">
                    {num(p.wallets_per_day)}
                  </td>
                  <td data-label="je auswertbare Wallet" className="ck-num">
                    {num(p.reserved_per_evaluable_wallet)}
                  </td>
                  <td data-label="Warteschlange (Tage)" className="ck-num">
                    {num(p.days_to_clear_queue)}
                  </td>
                  <td data-label="Freigabe nötig">
                    {p.needs_approval ? "ja" : "nein"}
                  </td>
                </tr>
              ))}
            </Table>
          ) : null}
          {model.calibration ? (
            <Details
              summary={`Kalibrierung: ${plain(model.calibration.verdict, 40)}`}
            >
              <p className="ck-note">
                Zeitraum {when(model.calibration.since)} –{" "}
                {when(model.calibration.until)}: beantwortete Anfragen{" "}
                {Object.entries(model.calibration.answered_by_method)
                  .map(([k, v]) => `${k} ${num(v)}`)
                  .join(", ")}
                . Erwartung bei 1 Credit je Aufruf:{" "}
                {num(model.calibration.predicted_if_billed_1)}; bei Worst Case:{" "}
                {num(model.calibration.predicted_if_worst_case)}.
              </p>
              <ol className="ck-plain-list">
                {model.calibration.plan.map((step) => (
                  <li key={step}>{plain(step, 200)}</li>
                ))}
              </ol>
            </Details>
          ) : null}
        </>
      )}
    </Panel>
  );
}
