"use client";
import { Children } from "react";
import { SortableGroup } from "./sortable";
import {
  Wallet,
  ChartNoAxesCombined,
  Crosshair,
  Layers,
  Radar,
  ShieldHalf,
  type LucideIcon,
} from "lucide-react";
import { num } from "@/lib/cockpit";
import {
  isBook,
  phaseText,
  ratio,
  sol,
  word,
  type Book,
  type PilotView,
} from "@/lib/paper-trading";
import { operationsProblem, useOperations, usePilotView } from "./operations";
export function KpiCard({
  id,
  title,
  value,
  detail,
  icon: Icon,
  positive = false,
  negative = false,
}: {
  id: string;
  title: string;
  value: string;
  detail: string;
  icon: LucideIcon;
  positive?: boolean;
  negative?: boolean;
}) {
  return (
    <article className="kpi-card" data-kpi={id}>
      <div className="kpi-label">
        <Icon size={17} />
        <span>{title}</span>
      </div>
      <strong
        title={value}
        className={[
          positive ? "positive" : negative ? "negative" : "",
          /^[+\-−]?\d/.test(value) ? "" : "kpi-text",
        ]
          .filter(Boolean)
          .join(" ")}
      >
        {value}
      </strong>
      <div className="kpi-detail" title={detail}>
        <span>{detail}</span>
      </div>
    </article>
  );
}
function bookOf(view: PilotView | null, rule: string): Book | null {
  const found = view?.books.find((b) => b.rule === rule);
  return found && isBook(found) ? found : null;
}

function short(book: Book | null): string {
  if (!book) return "–";
  if (!book.closed_trades) return "kein Trade";
  return sol(book.pnl_after_all_costs_lamports, { sign: true });
}

// Every figure is the chosen pilot's own (one book each, never added up
// across books or pilots). Missing data is said, never filled in.
export function KpiRow() {
  const ops = useOperations();
  const view = usePilotView();
  const problem = operationsProblem(ops);
  const agents = bookOf(view, "AGENTS");
  const flow = bookOf(view, "FLOW_MOMENTUM");
  const first = bookOf(view, "FIRST_SECURE_INSTANT");
  const status = view?.status;
  const live = view?.live;
  const name = view ? `PILOT${String(view.number).padStart(2, "0")}` : "–";
  const selection = view?.activity?.selection;
  const credits = view?.activity?.resources.reserved_credits;
  const share =
    credits?.used != null && credits.limit
      ? Math.min(100, (credits.used / credits.limit) * 100)
      : null;
  const agentsNet = agents?.closed_trades
    ? agents.pnl_after_all_costs_lamports
    : null;
  const cards = (
    <>
      <KpiCard
        id="Runner"
        title="Runner"
        value={status ? phaseText(status.phase) : "–"}
        detail={
          problem ??
          (live && !live.problem
            ? `${name} · Zwischenstand ${live.stale ? "veraltet" : "aktuell"}`
            : `${name} · ${word(status?.stream_end ?? null)}`)
        }
        icon={Radar}
      />
      <KpiCard
        id="Paper Portfolio"
        title="Paper-Portfolio AGENTS"
        value={
          agents?.portfolio_value_lamports != null
            ? sol(agents.portfolio_value_lamports)
            : agents
              ? "nicht belegbar"
              : "–"
        }
        detail={
          agents
            ? `Start ${sol(agents.capital_lamports)} · ${
                agents.portfolio_value_lamports != null
                  ? "alle Positionen geschlossen"
                  : "Position ohne belegten Exit"
              }`
            : (problem ?? "kein Buch")
        }
        icon={Wallet}
      />
      <KpiCard
        id="Net PnL"
        title="Netto-PnL nach Kosten"
        value={agents ? short(agents) : "nicht ausgewertet"}
        detail={`AGENTS · FLOW ${short(flow)} · FSI ${short(first)}`}
        icon={ChartNoAxesCombined}
        positive={agentsNet != null && agentsNet > 0}
        negative={agentsNet != null && agentsNet < 0}
      />
      <KpiCard
        id="Trades"
        title="Trades je Buch"
        value={
          view
            ? [agents, flow, first]
                .map((b) => (b ? b.closed_trades : "–"))
                .join(" / ")
            : "–"
        }
        detail={`AGENTS / FLOW / FSI · ohne Exit ${
          view
            ? [agents, flow, first]
                .map((b) =>
                  b ? b.unresolved_positions + (b.open_positions ?? 0) : "–",
                )
                .join(" / ")
            : "–"
        }`}
        icon={Layers}
      />
      <KpiCard
        id="Hit Rate"
        title="Trefferquote AGENTS"
        value={
          agents?.hit_rate != null ? ratio(agents.hit_rate) : "nicht messbar"
        }
        detail={
          agents
            ? `${agents.wins ?? 0} Gewinn · ${agents.losses ?? 0} Verlust · kleine Stichprobe`
            : "kein Buch"
        }
        icon={Crosshair}
      />
      <KpiCard
        id="Market"
        title="Marktbeobachtung"
        value={selection?.pool != null ? num(selection.pool) : "–"}
        detail={
          view?.activity
            ? `Kandidaten · ${num(view.activity.candidates?.screened_curves ?? 0)} geprüft · ${num(
                view.activity.follows.length,
              )} verfolgt`
            : (problem ?? "keine Laufzahlen")
        }
        icon={Radar}
      />
      <article className="kpi-card" data-kpi="Credits">
        <div className="kpi-label">
          <ShieldHalf size={17} />
          <span>Reservierte Credits</span>
        </div>
        <div className="risk-kpi">
          <strong>{credits?.used != null ? num(credits.used) : "–"}</strong>
          <div>
            <div className="meter">
              <i style={{ width: `${share ?? 0}%` }} />
            </div>
            <small>
              {credits?.used == null && view ? "noch nicht erfasst · " : ""}
              von {credits?.limit != null ? num(credits.limit) : "–"} je Lauf
            </small>
          </div>
        </div>
      </article>
    </>
  );
  const labels = [
    "Runner",
    "Paper Portfolio",
    "Net PnL",
    "Trades",
    "Hit Rate",
    "Market",
    "Credits",
  ];
  const items = Children.toArray(cards.props.children).map(
    (content, index) => ({
      id: labels[index],
      label: labels[index],
      content,
    }),
  );
  return (
    <section
      aria-label="Kennzahlen des gewählten Paper-Piloten"
      data-source="pilot"
    >
      <SortableGroup
        group="kpis"
        className="kpi-row"
        label="KPI-Karten umsortieren"
        items={items}
      />
    </section>
  );
}
