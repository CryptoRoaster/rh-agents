"use client";
import dynamic from "next/dynamic";
import { ShieldCheck, CircleHelp } from "lucide-react";
import { SortableGroup } from "./console/sortable";
import { Sidebar } from "./console/sidebar";
import { TopBar } from "./console/top-bar";
import { MarketFeedIndicator } from "./console/market-feed";
import { KpiRow } from "./console/kpi-card";
import { ActivityFeed } from "./console/activity-feed";
import { AgentNetwork } from "./console/agent-network";
import { AgentOverview } from "./console/agent-card";
import { SolanaPanel } from "./console/solana-panel";
import {
  MarketAnalytics,
  RiskDistribution,
  RecentTrades,
  OpenPositions,
} from "./console/lower-panels";
const EquityChart = dynamic(() => import("./equity-chart"), {
  ssr: false,
  loading: () => (
    <section className="panel chart-loading">Lade Paper-Equity-Chart …</section>
  ),
});
export function Dashboard() {
  return (
    <div className="workspace">
      <a className="skip-link" href="#dashboard">
        Zum Dashboard springen
      </a>
      <Sidebar />
      <div className="main-wrap">
        <TopBar />
        <main id="dashboard">
          <div className="demo-banner">
            <span>
              <CircleHelp size={13} />
              <strong>Paper-Arbeitsbereich</strong> · Portfolio, Performance und
              Agentenaktivität sind illustrative Demodaten. Echte Daten sind als
              solche gekennzeichnet.
            </span>
            <span>
              <ShieldCheck size={13} />
              SENTINEL: AKTIV{" "}
              <span className="policy-note">
                Paper-Policy · keine Laufzeit-Telemetrie
              </span>
            </span>
          </div>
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
                  label: "Markt- und Signalanalyse",
                  content: <MarketAnalytics />,
                },
                {
                  id: "risk",
                  label: "Risikoverteilung",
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
              <ShieldCheck size={12} /> Echte Marktdaten / simulierte Ausführung
              · Live-Ausführung deaktiviert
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
