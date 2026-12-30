"use client";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import Link from "next/link";
import { useScrollMemory } from "@/lib/scroll";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  Activity,
  ChartScatter,
  Coins,
  FlaskConical,
  Gauge,
  History,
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
import { PRODUCT } from "@/components/console/sidebar";
import { usePoll, type Polled } from "../use-poll";

// The six areas of the intelligence, in the order of the control centre.
export const MAIN = [
  { href: "/solana/intelligence", title: "Leitstelle", icon: LayoutDashboard },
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
  {
    href: "/solana/signal-intelligence",
    title: "Signal Intelligence",
    icon: Radar,
  },
  { href: "/solana/operations", title: "Betrieb & Budget", icon: Coins },
] as const;
// The views of single observation runs: kept, but no part of the daily work.
export const MORE = [
  { href: "/solana", title: "Übersicht", icon: History },
  { href: "/solana/token", title: "Token Discovery", icon: Gauge },
  { href: "/solana/rug", title: "Rug Intelligence", icon: ShieldAlert },
  { href: "/solana/monitoring", title: "Monitoring", icon: Activity },
  { href: "/solana/system", title: "System & Budget", icon: Coins },
] as const;
export const AREAS = [...MAIN, ...MORE] as const;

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

const OWN: string[] = [
  "/solana/intelligence",
  "/solana/market-intelligence",
  "/solana/signal-intelligence",
  "/solana/operations",
];
const RUN_PARAM = "lauf";
const RUN_VALUE =
  /^(all|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;

export function CockpitShell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  useScrollMemory(pathname);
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
    MORE[0];
  // The hub, the research, the market comparison and the signals read the wallet
  // memory, never an observation run: no run selection and no observer mode; each
  // page names its own data state.
  const own = OWN.includes(area.href);
  const past = MORE.some((item) => item.href === area.href);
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
      <div className="workspace ck-one-nav">
        <a className="skip-link" href="#ck-main">
          Zum Inhalt springen
        </a>
        <aside className="ck-side" lang="de">
          <Link
            href="/"
            className="brand-mark"
            aria-label="RH Agents Dashboard"
          >
            rh<span>/</span>
          </Link>
          <nav className="ck-rail" aria-label="Solana-Bereiche">
            <ul>
              {MAIN.map((item, index) => (
                <AreaLink
                  key={item.href}
                  item={item}
                  number={index + 1}
                  suffix={suffix}
                  current={!paper && item.href === area.href}
                />
              ))}
            </ul>
            <details key={past ? area.href : "closed"} open={past && !paper}>
              <summary>Einzelne Läufe</summary>
              <ul>
                {MORE.map((item) => (
                  <AreaLink
                    key={item.href}
                    item={item}
                    suffix={suffix}
                    current={!paper && item.href === area.href}
                  />
                ))}
              </ul>
            </details>
          </nav>
          <nav className="ck-rail ck-product" aria-label="Hauptnavigation">
            <ul>
              {PRODUCT.map(({ href, title, icon: Icon }) => (
                <li key={href}>
                  <Link
                    href={href}
                    aria-current={
                      paper && href === PAPER.href ? "page" : undefined
                    }
                  >
                    <Icon size={16} aria-hidden="true" />
                    {title}
                  </Link>
                </li>
              ))}
            </ul>
          </nav>
          <p className="ck-rail-note">
            <ShieldCheck size={15} aria-hidden="true" /> Nur lesend: kein
            Handel, keine Freigabe, keine Signatur, keine Provider-Abfrage.
          </p>
        </aside>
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
                    <strong>Solana</strong> › {area.title}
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
            <main id="ck-main" className="ck-main" tabIndex={-1}>
              {research ? null : area.href === "/solana/wallets" ? (
                // The discovery runs' data mode is history here: the wallet
                // memory has its own controller status (end of the page).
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

function AreaLink({
  item,
  number,
  suffix,
  current,
}: {
  item: (typeof AREAS)[number];
  number?: number;
  suffix: string;
  current: boolean;
}) {
  const Icon = item.icon;
  const ref = useRef<HTMLLIElement>(null);
  // On a phone the areas scroll sideways: the open one must be in sight.
  useEffect(() => {
    const list = ref.current?.parentElement;
    if (current && ref.current && list && list.scrollWidth > list.clientWidth)
      list.scrollLeft = ref.current.offsetLeft - list.offsetLeft - 24;
  }, [current]);
  return (
    <li ref={ref}>
      <Link
        href={`${item.href}${suffix}`}
        aria-current={current ? "page" : undefined}
      >
        {number ? (
          <span className="ck-rail-number" aria-hidden="true">
            {String(number).padStart(2, "0")}
          </span>
        ) : null}
        <Icon size={17} aria-hidden="true" />
        {item.title}
      </Link>
    </li>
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
