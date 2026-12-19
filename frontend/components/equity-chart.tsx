"use client";
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { clock } from "@/lib/cockpit";
import { equitySeries, isBook, sol, type Book } from "@/lib/paper-trading";
import {
  operationsProblem,
  useOperations,
  usePilotView,
} from "./console/operations";
import { PanelHeading } from "./console/ui";

const COLOURS: Record<string, string> = {
  AGENTS: "#1d5fd6",
  FLOW_MOMENTUM: "#6a35b0",
  FIRST_SECURE_INSTANT: "#8a4d00",
};

// Realized capital per book of the chosen pilot: the start, then each evidenced
// exit after all costs. No price between two recorded points is assumed; a
// position without a proven exit has no value (the line says where it starts).
export default function EquityChart() {
  const ops = useOperations();
  const view = usePilotView();
  const problem = operationsProblem(ops);
  const books: Book[] = (view?.books ?? []).filter(isBook);
  const series = books.map((book) => ({ book, points: equitySeries(book) }));
  const times = [
    ...new Set(series.flatMap((s) => s.points.map((p) => p.t))),
  ].sort((a, b) => a - b);
  // One row per recorded instant; a book without a point there carries its
  // last recorded value (a step line, exactly what the books recorded).
  const rows = times.map((t) => {
    const row: Record<string, number> = { t };
    for (const { book, points } of series) {
      const last = points.filter((p) => p.t <= t).at(-1);
      if (last) row[book.rule] = last.sol;
    }
    return row;
  });
  const agents = books.find((b) => b.rule === "AGENTS");
  return (
    <section className="panel equity-panel" data-source="pilot">
      <PanelHeading title="Paper-Equity je Buch">
        <span className="subtle-label">
          {view?.live
            ? "vorläufig · laufender Pilot"
            : "realisiert nach Kosten"}
        </span>
      </PanelHeading>
      <div className="equity-summary">
        <strong>
          {agents?.portfolio_value_lamports != null
            ? sol(agents.portfolio_value_lamports)
            : agents
              ? "nicht belegbar"
              : "–"}
        </strong>
        <span>AGENTS-Buch</span>
        {agents?.closed_trades ? (
          <span
            className={
              (agents.pnl_after_all_costs_lamports ?? 0) >= 0
                ? "positive"
                : "negative"
            }
          >
            {sol(agents.pnl_after_all_costs_lamports, { sign: true })} netto
          </span>
        ) : null}
      </div>
      {problem || !rows.length ? (
        <p className="solana-panel-state" role="status">
          {problem ??
            "Keine Equity-Punkte: dieser Pilot hat kein ausgewertetes Buch."}
        </p>
      ) : (
        <div
          className="equity-chart"
          role="img"
          aria-label={`Realisierte Paper-Equity je Buch: ${series
            .map(
              ({ book }) =>
                `${book.rule} ${sol(book.portfolio_value_lamports)}`,
            )
            .join(", ")}`}
        >
          <ResponsiveContainer
            width="100%"
            height="100%"
            minWidth={0}
            initialDimension={{ width: 700, height: 205 }}
          >
            <LineChart
              data={rows}
              margin={{ top: 16, right: 17, bottom: 4, left: 0 }}
            >
              <CartesianGrid vertical={false} stroke="var(--border)" />
              <XAxis
                dataKey="t"
                type="number"
                scale="time"
                domain={["dataMin", "dataMax"]}
                tickFormatter={(t: number) => clock(new Date(t).toISOString())}
                tickLine={false}
                axisLine={false}
                minTickGap={32}
                tick={{ fill: "var(--text-secondary)", fontSize: 10 }}
              />
              <YAxis
                domain={["auto", "auto"]}
                tickFormatter={(v: number) => v.toFixed(3)}
                width={48}
                tickLine={false}
                axisLine={false}
                tick={{ fill: "var(--text-secondary)", fontSize: 10 }}
              />
              <Tooltip
                labelFormatter={(t) => clock(new Date(Number(t)).toISOString())}
                formatter={(v, name) => [
                  `${Number(v).toFixed(4)} SOL`,
                  String(name),
                ]}
                contentStyle={{
                  fontSize: 11,
                  border: "1px solid var(--border)",
                  borderRadius: 5,
                }}
              />
              <Legend wrapperStyle={{ fontSize: 10 }} />
              {series.map(({ book }) => (
                <Line
                  key={book.rule}
                  type="stepAfter"
                  dataKey={book.rule}
                  stroke={COLOURS[book.rule]}
                  strokeWidth={2}
                  dot={{ r: 2 }}
                  connectNulls={false}
                  isAnimationActive={false}
                />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
      <div className="chart-caption">
        <span>Startkapital, dann jeder belegte Exit nach allen Kosten</span>
        <span>
          {books.some((b) => b.equity.unresolved_from)
            ? "Offene oder ungelöste Position: ab ihrem Einstieg kein Portfoliowert"
            : "keine Kurse zwischen zwei belegten Punkten"}
        </span>
      </div>
    </section>
  );
}
