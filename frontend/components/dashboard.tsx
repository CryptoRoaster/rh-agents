"use client";
import dynamic from "next/dynamic";
import { ShieldCheck, CircleHelp } from "lucide-react";
import Link from "next/link";
import {
  OperationsProvider,
  PilotPicker,
  usePilotView,
} from "./console/operations";
import { phaseText } from "@/lib/paper-trading";
import { clock } from "@/lib/cockpit";
import { SortableGroup } from "./console/sortable";
import { Sidebar } from "./console/sidebar";
import { TopBar } from "./console/top-bar";
import { MarketFeedIndicator } from "./console/market-feed";
import { KpiRow } from "./console/kpi-card";
import { ActivityFeed } from "./console/activity-feed";
import { AgentNetwork } from "./console/agent-network";
import { AgentOverview } from "./console/agent-card";
import { SolanaPanel } from "./console/solana-panel";
import { SeriesPanel } from "./console/series-panel";
import {
  MarketAnalytics,
  RiskDistribution,
  RecentTrades,
  OpenPositions,
} from "./console/lower-panels";
const EquityChart = dynamic(() => import("./equity-chart"), {
  ssr: false,
  loading: () => (
    <section className="panel chart-loading">Lade Paper-Equity …</section>
  ),
});
// What the banner says about the data: the chosen pilot, recorded or a
// running pilot's interim state, never demo figures.
function DataBanner() {
  const view = usePilotView();
  const live = view?.live;
  return (
    <div className="demo-banner" data-source="pilot">
      <span>
        <CircleHelp size={13} />
        <strong>Operative Leitstelle · Paper</strong> ·{" "}
        {view
          ? live && !live.problem
            ? `PILOT${String(view.number).padStart(2, "0")} ${live.phase === "ENDED" ? "Stream beendet, Auswertung folgt" : "läuft"} · vorläufiger Zwischenstand ${clock(live.as_of)}${live.stale ? " (veraltet)" : ""}`
            : `PILOT${String(view.number).padStart(2, "0")} · ${phaseText(view.status.phase)} · aufgezeichnete Laufdaten`
          : "Pilotdaten werden gelesen …"}{" "}
        · <PilotPicker />{" "}
        <Link
          href={
            view
              ? `/solana/paper-trading?pilot=${view.id}`
              : "/solana/paper-trading"
          }
        >
          Paper Trading im Detail
        </Link>
      </span>
      <span>
        <ShieldCheck size={13} />
        SENTINEL unverändert{" "}
        <span className="policy-note">
          trade_release NOT_GRANTED · keine Wallet
        </span>
      </span>
    </div>
  );
}

export function Dashboard() {
  return (
    <OperationsProvider>
      <DashboardBody />
    </OperationsProvider>
  );
}

function DashboardBody() {
  return (
    <div className="workspace">
      <a className="skip-link" href="#dashboard">
        Zum Dashboard springen
      </a>
      <Sidebar />
      <div className="main-wrap">
        <TopBar />
        <main id="dashboard">
          <DataBanner />
          <SeriesPanel />
          <KpiRow />
          <div className="top-grid">
            <EquityChart />
            <ActivityFeed />
            <AgentNetwork />
          </div>
          <AgentOverview />
          <SolanaPanel />
          <div className="lower-dashboard">
            <SortableGroup
              group="analytics"
              className="lower-row analytics-row"
              label="Analyse-Panels umsortieren"
              items={[
                {
                  id: "analytics",
                  label: "Marktbeobachtung",
                  content: <MarketAnalytics />,
                },
                {
                  id: "risk",
                  label: "Ressourcen je Lauf",
                  content: <RiskDistribution />,
                },
              ]}
            />
            <SortableGroup
              group="trading"
              className="lower-row trading-row"
              label="Handels-Panels umsortieren"
              items={[
                {
                  id: "trades",
                  label: "Letzte Trades",
                  content: <RecentTrades />,
                },
                {
                  id: "positions",
                  label: "Offene Positionen",
                  content: <OpenPositions />,
                },
              ]}
            />
          </div>
          <MarketFeedIndicator />
          <footer>
            <span>
              <ShieldCheck size={12} /> Aufgezeichnete Marktdaten / virtuelle
              Paper-Bücher · Live-Ausführung deaktiviert
            </span>
            <span>
              rh/agents <span className="footer-divider">/</span> Evidenz vor
              Ausführung.
            </span>
          </footer>
        </main>
      </div>
    </div>
  );
}
