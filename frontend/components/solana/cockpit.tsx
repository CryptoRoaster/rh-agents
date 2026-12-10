"use client";
import { useMemo, useState } from "react";
import { Pause, Play, RefreshCw, ShieldCheck } from "lucide-react";
import { Sidebar } from "@/components/console/sidebar";
import { PanelHeading } from "@/components/console/ui";
import {
  launchesPath,
  type LaunchDetail,
  type LaunchMode,
  type PriceQuality,
  type LaunchPage,
  type Phase,
  type Quality,
  type SolanaStatus,
  type SortKey,
} from "@/lib/solana";
import { Empty, Failed, Loading } from "@/components/scout/states";
import { DataQualityPanel } from "./data-quality";
import { WalletIntelligencePanel } from "./wallet-intelligence";
import { LaunchDetailView } from "./launch-detail";
import { LaunchFilters, LaunchTable } from "./launch-table";
import { ProvidersPanel } from "./providers";
import { ModeBanner, StatusStrip } from "./status";
import { usePoll } from "./use-poll";

const REFRESH_MS = 5_000;

// The Solana discovery cockpit. Read-only by construction: every request is a
// GET through the Solana proxy, there is no trade, approve or sign control, and
// the data mode (FIXTURE / LIVE OBSERVE / DISCONNECTED) is always on screen.
export function SolanaCockpit() {
  const [version, setVersion] = useState(0);
  const [auto, setAuto] = useState(true);
  const [sort, setSort] = useState<SortKey>("age");
  const [phase, setPhase] = useState<Phase | null>(null);
  const [quality, setQuality] = useState<Quality | null>(null);
  const [launchMode, setLaunchMode] = useState<LaunchMode | null>(null);
  const [priceQuality, setPriceQuality] = useState<PriceQuality | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const interval = auto ? REFRESH_MS : null;
  const path = useMemo(
    () => launchesPath(sort, phase, quality, launchMode, priceQuality),
    [sort, phase, quality, launchMode, priceQuality],
  );
  const status = usePoll<SolanaStatus>("status", interval, version);
  const launches = usePoll<LaunchPage>(path, interval, version);
  const detail = usePoll<LaunchDetail>(
    selected ? `launches/${selected}` : null,
    interval,
    version,
  );
  const mode =
    status.state === "ready"
      ? status.data.connection.display_mode
      : "DISCONNECTED";
  const reason =
    status.state === "ready"
      ? status.data.connection.reason
      : status.state === "error"
        ? `API ${status.message}`
        : "loading";
  return (
    <div className="workspace">
      <Sidebar current="solana" />
      <div className="main-wrap">
        <main id="solana" className="scout solana">
          <header className="scout-heading">
            <div>
              <h1>Solana Discovery</h1>
              <p>
                <ShieldCheck size={13} /> Read-only observation cockpit ·
                pump.fun first · free discovery, selective enrichment · a high
                score is not a BUY approval · UNKNOWN is not a safety PASS
              </p>
            </div>
            <div className="solana-actions">
              <button
                type="button"
                className="scout-refresh"
                aria-pressed={auto}
                onClick={() => setAuto((value) => !value)}
              >
                {auto ? <Pause size={13} /> : <Play size={13} />}
                {auto ? " Auto-refresh on (5 s)" : " Auto-refresh off"}
              </button>
              <button
                type="button"
                className="scout-refresh"
                onClick={() => setVersion((value) => value + 1)}
              >
                <RefreshCw size={13} /> Reload
              </button>
            </div>
          </header>
          <ModeBanner mode={mode} reason={reason} />
          {status.state === "loading" ? (
            <Loading what="Observer status" />
          ) : null}
          {status.state === "error" ? (
            <Failed what="Observer status" message={status.message} />
          ) : null}
          {status.state === "ready" ? (
            <StatusStrip status={status.data} />
          ) : null}
          {status.state === "ready" ? (
            <ProvidersPanel status={status.data} />
          ) : null}
          {status.state === "ready" ? (
            <DataQualityPanel
              status={status.data}
              interval={interval}
              version={version}
            />
          ) : null}
          {status.state === "ready" ? (
            <WalletIntelligencePanel interval={interval} version={version} />
          ) : null}
          <div className="scout-grid">
            <section className="panel" aria-label="Discovered tokens">
              <PanelHeading title="Discovered tokens">
                <LaunchFilters
                  sort={sort}
                  phase={phase}
                  quality={quality}
                  launchMode={launchMode}
                  priceQuality={priceQuality}
                  onSort={setSort}
                  onPhase={setPhase}
                  onQuality={setQuality}
                  onLaunchMode={setLaunchMode}
                  onPriceQuality={setPriceQuality}
                />
              </PanelHeading>
              {launches.state === "loading" ? (
                <Loading what="Discovered tokens" />
              ) : null}
              {launches.state === "error" ? (
                <Failed what="Discovered tokens" message={launches.message} />
              ) : null}
              {launches.state === "ready" ? (
                launches.data.items.length === 0 ? (
                  <Empty>No launch observed for this filter.</Empty>
                ) : (
                  <LaunchTable
                    launches={launches.data.items}
                    selected={selected}
                    onSelect={setSelected}
                  />
                )
              ) : null}
            </section>
            <section className="panel" aria-label="Launch detail">
              <PanelHeading title="Observation" />
              {selected === null ? (
                <Empty>
                  Select a token to see its score, history and outcomes.
                </Empty>
              ) : detail.state === "loading" ? (
                <Loading what="Launch" />
              ) : detail.state === "error" ? (
                <Failed what="Launch" message={detail.message} />
              ) : (
                <LaunchDetailView launch={detail.data} />
              )}
            </section>
          </div>
        </main>
      </div>
    </div>
  );
}
