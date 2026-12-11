"use client";
import { Children } from "react";
import { SortableGroup } from "./sortable";
import {
  Wallet,
  ChartNoAxesCombined,
  Crosshair,
  Layers,
  Radar,
  ToggleRight,
  ShieldHalf,
  type LucideIcon,
} from "lucide-react";
import { DemoLabel } from "./ui";
function Sparkline({ variant = 0 }: { variant?: number }) {
  return (
    <svg className="sparkline" viewBox="0 0 85 35" aria-hidden="true">
      <path
        d={
          variant === 1
            ? "M0 27L8 22L16 26L23 11L30 23L40 19L49 26L58 8L66 22L74 17L85 8"
            : "M0 32L7 24L15 27L23 20L30 21L38 14L47 16L53 9L62 11L69 6L77 7L85 2"
        }
        fill="none"
        stroke="currentColor"
        strokeWidth="1.4"
      />
    </svg>
  );
}
export function KpiCard({
  id,
  title,
  value,
  detail,
  icon: Icon,
  positive = false,
  chart = false,
}: {
  id: string;
  title: string;
  value: string;
  detail: string;
  icon: LucideIcon;
  positive?: boolean;
  chart?: boolean;
}) {
  return (
    <article className="kpi-card" data-kpi={id}>
      <div className="kpi-label">
        <Icon size={17} />
        <span>{title}</span>
      </div>
      <strong className={positive ? "positive" : ""}>{value}</strong>
      <div className="kpi-detail">
        <span className={positive ? "positive" : ""}>{detail}</span>
        {chart && <Sparkline variant={id === "Win Rate" ? 1 : 0} />}
      </div>
    </article>
  );
}
export function KpiRow() {
  const cards = (
    <>
      <KpiCard
        id="Paper Balance"
        title="Paper-Kontostand"
        value="$10,128.40"
        detail="▲ 1.28% (24h)"
        icon={Wallet}
        chart
      />
      <KpiCard
        id="Total PnL"
        title="Gesamt-PnL"
        value="+$128.40"
        detail="▲ $42.18 heute"
        icon={ChartNoAxesCombined}
        positive
        chart
      />
      <KpiCard
        id="Win Rate"
        title="Trefferquote"
        value="68.3%"
        detail="28 / 41 geschlossene Trades"
        icon={Crosshair}
        chart
      />
      <KpiCard
        id="Active Positions"
        title="Aktive Positionen"
        value="4"
        detail="2 RH / 2 BSC · paper"
        icon={Layers}
      />
      <KpiCard
        id="Market Candidates"
        title="Marktkandidaten"
        value="27"
        detail="32 geprüft · Demo"
        icon={Radar}
      />
      <article className="kpi-card" data-kpi="Trading Mode">
        <div className="kpi-label">
          <ToggleRight size={17} />
          <span>Handelsmodus</span>
        </div>
        <strong className="paper-mode">PAPER</strong>
        <div className="kpi-detail">Simulierte Ausführung</div>
      </article>
      <article className="kpi-card" data-kpi="Daily Risk Used">
        <div className="kpi-label">
          <ShieldHalf size={17} />
          <span>Tagesrisiko genutzt</span>
        </div>
        <div className="risk-kpi">
          <strong>12.8%</strong>
          <div>
            <div className="meter">
              <i style={{ width: "12.8%" }} />
            </div>
            <small>$64 / $500</small>
          </div>
        </div>
        <DemoLabel />
      </article>
    </>
  );
  const labels = [
    "Paper Balance",
    "Total PnL",
    "Win Rate",
    "Active Positions",
    "Market Candidates",
    "Trading Mode",
    "Daily Risk Used",
  ];
  const items = Children.toArray(cards.props.children).map(
    (content, index) => ({
      id: labels[index],
      label: labels[index],
      content,
    }),
  );
  return (
    <section aria-label="Illustrative Paper-Kennzahlen" data-source="demo">
      <SortableGroup
        group="kpis"
        className="kpi-row"
        label="KPI-Karten umsortieren"
        items={items}
      />
    </section>
  );
}
