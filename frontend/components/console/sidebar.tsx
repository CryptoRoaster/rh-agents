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
const links = [
  ["Dashboard", "dashboard", LayoutDashboard],
  ["Discovery", "scout", Radar],
  ["Solana", "solana", Sparkles],
  ["Agents", "agents", UsersRound],
  ["Trading", "trades", ArrowLeftRight],
  ["Analytics", "analytics", ChartNoAxesCombined],
  ["Positions", "positions", BriefcaseBusiness],
  ["Strategies", "controls", Workflow],
  ["Logs", "activity", ScrollText],
  ["Settings", "controls", Settings2],
] as const;
// `scout` and `solana` are their own pages; every other entry is a section of
// the dashboard.
const PAGES = new Set<string>(["scout", "solana"]);
export function Sidebar({
  current = "dashboard",
}: {
  current?: "dashboard" | "scout" | "solana";
}) {
  return (
    <aside className="sidebar">
      <a
        href={current === "dashboard" ? "#dashboard" : "/"}
        className="brand-mark"
        aria-label="RH Agents dashboard"
      >
        rh<span>/</span>
      </a>
      <nav aria-label="Main navigation">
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
              <Icon size={20} />
              <span>{name}</span>
            </a>
          );
        })}
      </nav>
      <div className="sidebar-foot">
        <ShieldCheck size={20} />
        <strong>Paper only</strong>
        <span>Observe. Validate.</span>
      </div>
    </aside>
  );
}
