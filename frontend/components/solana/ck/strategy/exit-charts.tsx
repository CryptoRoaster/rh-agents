"use client";
import { useMemo, useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { ExitRow } from "@/lib/data-quality";
import { signed, signedShare, type CurvePoint } from "@/lib/strategy";
import { chartRows, DATE, TIME, type ChartMetric } from "./charts";
import { Segments } from "./parts";

const TICK = { fill: "#5b6b86", fontSize: 11 };
const UP = "#067a63";
const DOWN = "#c23d55";
const METRICS = [
  ["net", "Netto"],
  ["drawdown", "Drawdown"],
] as const;

function Mark({ color }: { color: string }) {
  return (
    <span
      className="sr-dot"
      style={{ "--c": color } as React.CSSProperties}
      aria-hidden="true"
    />
  );
}

// The picked exits over time: cumulative net result or its fall from the top.
export function Curves({
  curves,
  names,
  colors,
  sample,
}: {
  curves: Record<string, CurvePoint[]>;
  names: Record<string, string>;
  colors: Record<string, string>;
  sample: string;
}) {
  const [metric, setMetric] = useState<ChartMetric>("net");
  const series = useMemo(
    () => Object.entries(curves).map(([id, curve]) => ({ id, curve })),
    [curves],
  );
  const rows = useMemo(() => chartRows(series, metric), [series, metric]);
  const span = rows.length > 1 ? rows[rows.length - 1].at - rows[0].at : 0;
  const oneDay = span < 129_600_000;
  return (
    <section className="sr-box sr-chart-box" aria-labelledby="sr-curves-title">
      <header>
        <h2 id="sr-curves-title">Gewählte Exits im Zeitverlauf</h2>
        <Segments
          label="Kennzahl der Exit-Kurve"
          options={METRICS}
          value={metric === "drawdown" ? "drawdown" : "net"}
          onChange={setMetric}
        />
      </header>
      <div className="sr-legend">
        {series.map(({ id, curve }) => (
          <span key={id} className="sr-key">
            <Mark color={colors[id]} /> {names[id]}
            {curve.length ? "" : " · keine Werte"}
          </span>
        ))}
      </div>
      {rows.length === 0 ? (
        <div className="sr-empty">Keine bewertete Position.</div>
      ) : (
        <div className="sr-plot">
          <ResponsiveContainer
            width="100%"
            height="100%"
            minWidth={0}
            initialDimension={{ width: 700, height: 250 }}
          >
            <LineChart
              data={rows}
              margin={{ top: 10, right: 16, bottom: 0, left: 0 }}
            >
              <CartesianGrid stroke="#e9edf4" vertical={false} />
              <XAxis
                dataKey="at"
                type="number"
                scale="time"
                domain={["dataMin", "dataMax"]}
                tick={TICK}
                tickLine={false}
                axisLine={false}
                minTickGap={40}
                tickFormatter={(at: number) =>
                  oneDay ? TIME.format(at) : DATE.format(at)
                }
              />
              <YAxis
                tick={TICK}
                tickLine={false}
                axisLine={false}
                width={58}
                tickFormatter={(v: number) => signed(v)}
              />
              <ReferenceLine y={0} stroke="#9eadc3" strokeDasharray="4 4" />
              <Tooltip
                isAnimationActive={false}
                cursor={{ stroke: "#8396af", strokeDasharray: "2 3" }}
                content={({ active, payload, label }) =>
                  active && payload?.length ? (
                    <div className="sr-tip">
                      <b>
                        {DATE.format(Number(label))}{" "}
                        {TIME.format(Number(label))} Uhr
                      </b>
                      {payload.map((item) => {
                        const id = String(item.dataKey);
                        return (
                          <div key={id}>
                            <Mark color={colors[id]} /> {names[id]}{" "}
                            {signed(Number(item.value))}
                          </div>
                        );
                      })}
                    </div>
                  ) : null
                }
              />
              {series
                .filter((s) => s.curve.length > 0)
                .map((s) => (
                  <Line
                    key={s.id}
                    type="stepAfter"
                    dataKey={s.id}
                    name={names[s.id]}
                    stroke={colors[s.id]}
                    strokeWidth={2}
                    dot={false}
                    activeDot={{ r: 4 }}
                    isAnimationActive={false}
                  />
                ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
      <footer>
        <small>
          {sample === "all"
            ? "Je Exit alle belegten Fälle; die Fallzahlen können sich unterscheiden"
            : "Alle Exits an denselben Fällen"}
        </small>
        <small>Werte in SOL · hypothetisch</small>
      </footer>
    </section>
  );
}

// The mean result per position of one family of rules, in the order of its
// parameter. The mean, not the sum: the numbers of cases may differ.
export function ExitColumns({
  title,
  rows,
  note,
}: {
  title: string;
  rows: ExitRow[];
  note: string;
}) {
  const items = rows
    .filter((r) => r.figures.positions > 0)
    .map((r) => ({
      name: r.name,
      mean: r.figures.mean ?? 0,
      roi: r.figures.roi,
      cases: r.figures.positions,
    }));
  if (items.length < 2) return null;
  return (
    <section className="sr-box sr-chart-box" aria-label={title}>
      <header>
        <h2>{title}</h2>
      </header>
      <div className="sr-plot sr-plot-low">
        <ResponsiveContainer
          width="100%"
          height="100%"
          minWidth={0}
          initialDimension={{ width: 420, height: 200 }}
        >
          <BarChart
            data={items}
            margin={{ top: 8, right: 4, bottom: 0, left: 0 }}
          >
            <CartesianGrid stroke="#e9edf4" vertical={false} />
            <XAxis
              dataKey="name"
              tick={{ ...TICK, fontSize: 10 }}
              tickLine={false}
              axisLine={false}
              interval={0}
              height={34}
              tickFormatter={(name: string) => name.split(" / ")[0]}
            />
            <YAxis
              tick={TICK}
              tickLine={false}
              axisLine={false}
              width={62}
              tickFormatter={(v: number) => signed(v, 3)}
            />
            <ReferenceLine y={0} stroke="#9eadc3" />
            <Tooltip
              isAnimationActive={false}
              cursor={{ fill: "#eef3fc" }}
              content={({ active, payload }) => {
                const item = payload?.[0]?.payload as
                  (typeof items)[number] | undefined;
                return active && item ? (
                  <div className="sr-tip">
                    <b>{item.name}</b>
                    <div>{signed(item.mean, 4)} SOL je Position</div>
                    <div>{signedShare(item.roi)} auf den Einsatz</div>
                    <div>{item.cases} Fälle</div>
                  </div>
                ) : null;
              }}
            />
            <Bar
              dataKey="mean"
              radius={4}
              maxBarSize={30}
              isAnimationActive={false}
            >
              {items.map((item) => (
                <Cell key={item.name} fill={item.mean < 0 ? DOWN : UP} />
              ))}
            </Bar>
          </BarChart>
        </ResponsiveContainer>
      </div>
      <footer>
        <small>{note} Mittelwert je Position in SOL.</small>
      </footer>
    </section>
  );
}
