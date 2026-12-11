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
} from "lucide-react";

export type ConsolePage = "dashboard" | "scout" | "solana" | "agents";

// One navigation for the whole product. `scout`, `solana` and `agents` are
// their own pages; every other entry is a section of the dashboard.
const links = [
  ["Dashboard", "dashboard", LayoutDashboard],
  ["Discovery", "scout", Radar],
  ["Solana", "solana", Sparkles],
  ["Agents", "agents", UsersRound],
  ["Handel", "trades", ArrowLeftRight],
  ["Analysen", "analytics", ChartNoAxesCombined],
  ["Positionen", "positions", BriefcaseBusiness],
  ["Strategien", "controls", Workflow],
  ["Protokoll", "activity", ScrollText],
  ["Einstellungen", "controls", Settings2],
] as const;
const PAGES = new Set<string>(["scout", "solana", "agents"]);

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
          const active = PAGES.has(id)
            ? current === id
            : current === "dashboard" && i === 0;
          const href = PAGES.has(id)
            ? `/${id}`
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
