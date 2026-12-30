import {
  LayoutDashboard,
  UsersRound,
  ArrowLeftRight,
  ChartNoAxesCombined,
  BriefcaseBusiness,
  Workflow,
  ScrollText,
  Settings2,
  ShieldCheck,
  Radar,
  Sparkles,
  ChartCandlestick,
} from "lucide-react";

export type ConsolePage =
  "dashboard" | "scout" | "solana" | "paper-trading" | "agents";

// One navigation for the whole product. `scout`, `solana`, `paper-trading`
// and `agents` are their own pages; every other entry is a section of the
// dashboard.
const links = [
  ["Dashboard", "dashboard", LayoutDashboard],
  ["Discovery", "scout", Radar],
  ["Solana", "solana", Sparkles],
  ["Paper Trading", "paper-trading", ChartCandlestick],
  ["Agents", "agents", UsersRound],
  ["Handel", "trades", ArrowLeftRight],
  ["Analysen", "analytics", ChartNoAxesCombined],
  ["Positionen", "positions", BriefcaseBusiness],
  ["Strategien", "controls", Workflow],
  ["Protokoll", "activity", ScrollText],
  ["Einstellungen", "controls", Settings2],
] as const;
const PAGES: Record<string, string> = {
  scout: "/scout",
  solana: "/solana/intelligence",
  "paper-trading": "/solana/paper-trading",
  agents: "/agents",
};

// The Solana pages have a navigation of their own; it takes these from here, so
// that no page shows two columns of navigation beside each other.
export const PRODUCT = [
  { href: "/", title: "Dashboard", icon: LayoutDashboard },
  { href: PAGES.scout, title: "Discovery", icon: Radar },
  {
    href: PAGES["paper-trading"],
    title: "Paper Trading",
    icon: ChartCandlestick,
  },
  { href: PAGES.agents, title: "Agents", icon: UsersRound },
] as const;

export function Sidebar({ current = "dashboard" }: { current?: ConsolePage }) {
  return (
    <aside className="sidebar">
      <a
        href={current === "dashboard" ? "#dashboard" : "/"}
        className="brand-mark"
        aria-label="RH Agents Dashboard"
      >
        rh<span>/</span>
      </a>
      <nav aria-label="Hauptnavigation">
        {links.map(([name, id, Icon], i) => {
          const page = PAGES[id];
          const active = page
            ? current === id
            : current === "dashboard" && i === 0;
          const href = page
            ? page
            : current === "dashboard"
              ? `#${id}`
              : `/#${id}`;
          return (
            <a
              key={name}
              href={href}
              className={`nav-link ${active ? "active" : ""}`}
              aria-current={active ? "page" : undefined}
            >
              <Icon size={20} aria-hidden="true" />
              <span>{name}</span>
            </a>
          );
        })}
      </nav>
      <div className="sidebar-foot">
        <ShieldCheck size={20} aria-hidden="true" />
        <strong>Nur Paper</strong>
        <span>Beobachten. Prüfen.</span>
      </div>
    </aside>
  );
}
