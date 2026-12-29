"use client";
import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  Activity,
  ChartScatter,
  Coins,
  FlaskConical,
  Gauge,
  LayoutDashboard,
  Radar,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Wallet,
} from "lucide-react";
import {
  ALL_RUNS,
  connectionReason,
  runOptionLabel,
  type RunCatalog,
} from "@/lib/cockpit";
import type { SolanaStatus, StatusDatabase } from "@/lib/solana";
import { Sidebar } from "@/components/console/sidebar";
import { usePoll, type Polled } from "../use-poll";

export const AREAS = [
  { href: "/solana", title: "Übersicht", icon: LayoutDashboard },
  { href: "/solana/token", title: "Token Discovery", icon: Gauge },
  {
    href: "/solana/market-intelligence",
    title: "Market Intelligence",
    icon: ChartScatter,
  },
  { href: "/solana/wallets", title: "Wallet Intelligence", icon: Wallet },
  {
    href: "/solana/strategy-research",
    title: "Strategy Research",
    icon: FlaskConical,
  },
  { href: "/solana/signal-intelligence", title: "Signale", icon: Radar },
  { href: "/solana/rug", title: "Rug Intelligence", icon: ShieldAlert },
  { href: "/solana/monitoring", title: "Monitoring", icon: Activity },
  { href: "/solana/system", title: "System & Budget", icon: Coins },
] as const;

// Paper trading lives under /solana but is its own page of the main
// navigation (its pilots are not observation runs): it has no area tab and no
// run selection; it chooses its pilot itself.
export const PAPER = {
  href: "/solana/paper-trading",
  title: "Paper Trading",
} as const;

interface CockpitState {
  // The run requested in the URL (`lauf`), `all`, or null for the default
  // (the latest run, as the API picks it).
  run: string | null;
  version: number;
  reload: () => void;
  catalog: RunCatalog | null;
}

const Cockpit = createContext<CockpitState>({
  run: null,
  version: 0,
  reload: () => undefined,
  catalog: null,
});

export function useCockpit() {
  return useContext(Cockpit);
}

// A read of the per-run API: no polling (a finished run does not change);
// "Neu laden" reads again.
export function useRead<T>(path: string | null) {
  const { version } = useCockpit();
  return usePoll<T>(path, null, version);
}

const RUN_PARAM = "lauf";
const RUN_VALUE =
  /^(all|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;

export function CockpitShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const params = useSearchParams();
  const router = useRouter();
  const requested = params.get(RUN_PARAM);
  const run = requested && RUN_VALUE.test(requested) ? requested : null;
  const [version, setVersion] = useState(0);
  const reload = useCallback(() => setVersion((value) => value + 1), []);
  const catalog = usePoll<RunCatalog>("runs", null, version);
  // The data mode is re-read every 30 s: a run that stops or loses its
  // heartbeat must not keep looking live.
  const status = usePoll<SolanaStatus>("status", 30_000, version);
  const ready = catalog.state === "ready" ? catalog.data : null;
  const paper = pathname.startsWith(PAPER.href);
  const area =
    AREAS.find((item) => item.href === pathname) ??
    AREAS.find(
      (item) => item.href !== "/solana" && pathname.startsWith(item.href),
    ) ??
    AREAS[0];
  // The research, the market comparison and the signals read the wallet memory,
  // never an observation run: no run selection and no observer mode; each page
  // names its own data state.
  const own =
    area.href === "/solana/market-intelligence" ||
    area.href === "/solana/signal-intelligence";
  const research = own || area.href === "/solana/strategy-research";
  const value = useMemo(
    () => ({ run, version, reload, catalog: ready }),
    [run, version, reload, ready],
  );
  const suffix = run ? `?${RUN_PARAM}=${run}` : "";
  const selectRun = (next: string) => {
    const query = new URLSearchParams(params.toString());
    if (next) query.set(RUN_PARAM, next);
    else query.delete(RUN_PARAM);
    const text = query.toString();
    router.replace(text ? `${pathname}?${text}` : pathname);
  };
  return (
    <Cockpit.Provider value={value}>
      <div className="workspace">
        <a className="skip-link" href="#ck-main">
          Zum Inhalt springen
        </a>
        <Sidebar current={paper ? "paper-trading" : "solana"} />
        <div className="main-wrap">
          <div className="ck" lang="de">
            <header className="ck-top">
              <div className="ck-title">
                <p className="ck-eyebrow">
                  <Link href="/">rh/agents</Link>{" "}
                  <span aria-hidden="true">/</span> Solana Intelligence
                </p>
                {research ? (
                  <p className="ck-crumb">
                    <strong>{own ? "Solana" : "Wallet Intelligence"}</strong> ›{" "}
                    {own ? area.title : "Strategieanalyse"}
                  </p>
                ) : (
                  <h1>{paper ? PAPER.title : area.title}</h1>
                )}
              </div>
              <div className="ck-top-tools">
                {paper || research ? null : (
                  <label className="ck-field">
                    Lauf
                    <select
                      className="ck-run"
                      value={run ?? ""}
                      onChange={(event) => selectRun(event.target.value)}
                      aria-describedby="ck-run-hint"
                    >
                      <option value="">
                        {ready?.runs[0]
                          ? `Neuester Lauf (${ready.runs[0].label})`
                          : "Neuester Lauf"}
                      </option>
                      {ready?.runs.map((item) => (
                        <option key={item.run_id} value={item.run_id}>
                          {runOptionLabel(item)}
                        </option>
                      ))}
                      <option value={ALL_RUNS}>
                        Alle Läufe (Werte gemischt)
                      </option>
                    </select>
                  </label>
                )}
                {paper || research ? null : (
                  <span id="ck-run-hint" className="ck-sr">
                    Die Auswahl gilt für alle Bereiche. Ohne Auswahl wird der
                    neueste Lauf gezeigt; Läufe werden nie stillschweigend
                    gemischt.
                  </span>
                )}
                <button type="button" className="ck-button" onClick={reload}>
                  <RefreshCw size={16} aria-hidden="true" /> Neu laden
                </button>
              </div>
            </header>
            <nav className="ck-tabs" aria-label="Solana-Bereiche">
              <ul>
                {AREAS.map((item) => {
                  const Icon = item.icon;
                  const current = !paper && item.href === area.href;
                  return (
                    <li key={item.href}>
                      <Link
                        href={`${item.href}${suffix}`}
                        aria-current={current ? "page" : undefined}
                      >
                        <Icon size={17} aria-hidden="true" />
                        {item.title}
                      </Link>
                    </li>
                  );
                })}
              </ul>
              <p className="ck-tabs-note">
                <ShieldCheck size={15} aria-hidden="true" /> Nur lesend: kein
                Handel, keine Freigabe, keine Signatur, keine Provider-Abfrage.
              </p>
            </nav>
            <main id="ck-main" className="ck-main" tabIndex={-1}>
              {research ? null : area.href === "/solana/wallets" ? (
                // The discovery runs' data mode is history here: the wallet
                // memory has its own controller status (top of the page).
                <details className="ck-history" data-ck="discovery-history">
                  <summary>
                    Discovery-Läufe (historisch, gilt nicht für die
                    Wallet-Datenbank)
                  </summary>
                  <DataMode status={status} />
                </details>
              ) : (
                <DataMode status={status} />
              )}
              {catalog.state === "error" ? (
                <div className="ck-banner" data-tone="error" role="alert">
                  <strong>Läufe nicht lesbar.</strong> Schnittstelle antwortet
                  mit {catalog.message}. Die Bereiche zeigen keine Ersatzwerte.
                </div>
              ) : null}
              {children}
            </main>
          </div>
        </div>
      </div>
    </Cockpit.Provider>
  );
}

// Names what the data is. Fixture data is never shown as live; a run without a
// fresh heartbeat, or an unreachable API, is "keine Live-Verbindung".
function DataMode({ status }: { status: Polled<SolanaStatus> }) {
  if (status.state === "loading") return null;
  if (status.state === "error")
    return (
      <div
        className="ck-banner"
        data-tone="error"
        role="status"
        aria-label="Datenmodus: keine Verbindung"
      >
        <strong>Keine Verbindung zur Schnittstelle.</strong>
        <span>
          Antwort: {status.message}. Angezeigte Werte sind nicht aktuell.
        </span>
      </div>
    );
  const { connection, databases, observer_now: observerNow } = status.data;
  // With several databases the primary's newest run is not the whole picture:
  // live only when a database's own newest run is connected right now.
  const live = observerNow
    ? observerNow.state === "CONNECTED"
    : connection.display_mode === "LIVE_OBSERVE";
  if (connection.display_mode === "FIXTURE")
    return (
      <div
        className="ck-banner"
        data-tone="warn"
        role="status"
        aria-label="Datenmodus: Testdaten"
      >
        <strong>Testdaten (Fixture).</strong>
        <span>
          Synthetische, gekennzeichnete Daten – nie auf einer Chain, nicht live.
        </span>
      </div>
    );
  if (live)
    return (
      <div className="ck-banner" role="status" aria-label="Datenmodus: live">
        <strong>Live-Beobachtung läuft.</strong>
        <span>
          Ein Observer liest gerade einen echten Provider
          {observerNow ? ` (${observerNow.databases.join(", ")})` : ""}. Das
          Cockpit selbst liest nur die Datenbank.
        </span>
        <DatabaseList databases={databases} />
      </div>
    );
  return (
    <div
      className="ck-banner"
      role="status"
      aria-label="Datenmodus: keine Live-Verbindung"
    >
      <strong>Keine Live-Verbindung.</strong>
      <span>
        {connectionReason(connection.reason)} Die Daten sind aufgezeichnet und
        ändern sich nicht, solange kein genehmigter Lauf aktiv ist.
      </span>
      <DatabaseList databases={databases} />
    </div>
  );
}

// Each database the cockpit reads, its role and its newest run's state. A run
// that has ended is shown as ended: its recorded status is history.
function DatabaseList({ databases }: { databases?: StatusDatabase[] }) {
  if (!databases || databases.length < 2) return null;
  return (
    <ul className="ck-dbs" aria-label="Beobachtungsdatenbanken">
      {databases.map((item) => (
        <li key={item.name}>
          <strong>{item.name}</strong> ·{" "}
          {item.role === "PRIMARY" ? "Primär" : "Zusätzlich"} · Schema{" "}
          {item.schema_version} ·{" "}
          {item.newest_run === null
            ? "kein Lauf"
            : item.connection.connected
              ? "Lauf aktiv"
              : `letzter Lauf beendet${
                  item.newest_run.stopped_at
                    ? ` ${new Date(item.newest_run.stopped_at).toLocaleString("de-DE")}`
                    : ""
                }${item.newest_run.stop_reason ? ` (${item.newest_run.stop_reason})` : ""}`}
        </li>
      ))}
    </ul>
  );
}
