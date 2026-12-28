"use client";
import { useMemo, useState } from "react";
import {
  CartesianGrid,
  LabelList,
  Line,
  LineChart,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  SERIES,
  signed,
  signedShare,
  type CurvePoint,
  type StrategyId,
  type StrategyView,
} from "@/lib/strategy";
import { Dot, Segments } from "./parts";

export type ChartMetric = "net" | "drawdown" | "return";
const METRICS = [
  ["net", "Netto-PnL"],
  ["drawdown", "Drawdown"],
  ["return", "Rendite"],
] as const;
const TITLES: Record<ChartMetric, string> = {
  net: "Ergebnis im Zeitverlauf",
  drawdown: "Rückgang vom Höchststand",
  return: "Rendite auf die Summe der Einsätze",
};

export function Spark({
  points,
  id,
}: {
  points: CurvePoint[];
  id: StrategyId;
}) {
  if (points.length < 2) return null;
  const values = [0, ...points.map((p) => p.net)];
  const low = Math.min(...values);
  const span = Math.max(...values) - low || 1;
  const line = values
    .map(
      (v, i) =>
        `${((i * 120) / (values.length - 1)).toFixed(1)},${(40 - (36 * (v - low)) / span).toFixed(1)}`,
    )
    .join(" ");
  const color = SERIES[id].color;
  return (
    <svg
      className="sr-spark"
      viewBox="0 0 120 44"
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      <defs>
        <linearGradient id={`sr-g-${id}`} x2="0" y2="1">
          <stop stopColor={color} stopOpacity=".21" />
          <stop offset="1" stopColor={color} stopOpacity="0" />
        </linearGradient>
      </defs>
      <polygon points={`0,44 ${line} 120,44`} fill={`url(#sr-g-${id})`} />
      <polyline
        points={line}
        fill="none"
        stroke={color}
        strokeWidth="2"
        strokeLinejoin="round"
        vectorEffect="non-scaling-stroke"
      />
    </svg>
  );
}

export type Row<K extends string = StrategyId> = { at: number } & Partial<
  Record<K, number>
>;

// One row per exit time; each series keeps its last value until its next
// position closes, so the shared tooltip shows all of them at one moment.
export function chartRows<K extends string>(
  strategies: { id: K; curve: CurvePoint[] }[],
  metric: ChartMetric,
): Row<K>[] {
  const times = [
    ...new Set(strategies.flatMap((s) => s.curve.map((p) => Date.parse(p.at)))),
  ].sort((a, b) => a - b);
  if (times.length === 0) return [];
  const span = times[times.length - 1] - times[0];
  const start = times[0] - Math.max(60_000, span * 0.02);
  const rows = [{ at: start }, ...times.map((at) => ({ at }))] as Row<K>[];
  for (const s of strategies) {
    if (s.curve.length === 0) continue;
    const at = new Map(s.curve.map((p) => [Date.parse(p.at), p[metric]]));
    let value = 0;
    for (const row of rows) {
      value = at.get(row.at) ?? value;
      Object.assign(row, { [s.id]: value });
    }
  }
  return rows;
}

const DAY = 86_400_000;

// Days without any recording between the first and the last plotted moment.
export function gapsOf(
  rows: { at: number }[],
  days: { day: string }[],
): { from: number; to: number }[] {
  if (rows.length < 2) return [];
  const seen = new Set(days.map((d) => d.day));
  const first = rows[0].at;
  const last = rows[rows.length - 1].at;
  const found: { from: number; to: number }[] = [];
  for (
    let day = Date.parse(new Date(first).toISOString().slice(0, 10)) + DAY;
    day + DAY <= last;
    day += DAY
  ) {
    if (seen.has(new Date(day).toISOString().slice(0, 10))) continue;
    const open = found[found.length - 1];
    if (open && open.to === day) open.to = day + DAY;
    else found.push({ from: day, to: day + DAY });
  }
  return found;
}

export const TIME = new Intl.DateTimeFormat("de-DE", {
  hour: "2-digit",
  minute: "2-digit",
});
export const DATE = new Intl.DateTimeFormat("de-DE", {
  day: "2-digit",
  month: "2-digit",
});

export function Performance({
  strategies,
  metric,
  onMetric,
  days,
  sample,
}: {
  strategies: StrategyView[];
  metric: ChartMetric;
  onMetric: (metric: ChartMetric) => void;
  days: { day: string }[];
  sample: string;
}) {
  const [hidden, setHidden] = useState<StrategyId[]>([]);
  const shown = useMemo(
    () => strategies.filter((s) => !hidden.includes(s.id)),
    [strategies, hidden],
  );
  const rows = useMemo(() => chartRows(shown, metric), [shown, metric]);
  const gaps = useMemo(() => gapsOf(rows, days), [rows, days]);
  const format = (value: number) =>
    metric === "return" ? signedShare(value) : signed(value);
  const oneDay =
    rows.length > 1 && rows[rows.length - 1].at - rows[0].at < DAY * 1.5;
  const open = shown.reduce((sum, s) => sum + (s.funnel.EXIT_UNKNOWN ?? 0), 0);
  const toggle = (id: StrategyId) =>
    setHidden((current) =>
      current.includes(id)
        ? current.filter((x) => x !== id)
        : current.length < strategies.length - 1
          ? [...current, id]
          : current,
    );
  return (
    <section className="sr-box sr-chart-box" aria-labelledby="sr-chart-title">
      <header>
        <h2 id="sr-chart-title">{TITLES[metric]}</h2>
        <Segments
          label="Kennzahl der Kurve"
          options={METRICS}
          value={metric}
          onChange={onMetric}
        />
      </header>
      <div
        className="sr-legend"
        role="group"
        aria-label="Kurven ein- und ausblenden"
      >
        {strategies.map((s) => (
          <button
            key={s.id}
            type="button"
            aria-pressed={!hidden.includes(s.id)}
            onClick={() => toggle(s.id)}
          >
            <Dot id={s.id} />{" "}
            {s.id === "M"
              ? "Momentum (Basis)"
              : `${SERIES[s.id].letter} ${SERIES[s.id].short}`}
            {s.curve.length === 0 ? " · keine Werte" : ""}
          </button>
        ))}
      </div>
      {rows.length === 0 ? (
        <div className="sr-empty">
          Keine bewertete Position für diese Einstellungen. Es wird keine Kurve
          gezeichnet.
        </div>
      ) : (
        <div className="sr-plot" data-testid="sr-plot">
          <ResponsiveContainer
            width="100%"
            height="100%"
            minWidth={0}
            initialDimension={{ width: 700, height: 250 }}
          >
            <LineChart
              data={rows}
              margin={{ top: 10, right: 32, bottom: 0, left: 0 }}
            >
              <CartesianGrid stroke="#e9edf4" vertical={false} />
              <XAxis
                dataKey="at"
                type="number"
                scale="time"
                domain={["dataMin", "dataMax"]}
                tick={{ fill: "#5b6b86", fontSize: 11 }}
                tickLine={false}
                axisLine={false}
                minTickGap={40}
                tickFormatter={(at: number) =>
                  oneDay ? TIME.format(at) : DATE.format(at)
                }
              />
              <YAxis
                tick={{ fill: "#5b6b86", fontSize: 11 }}
                tickLine={false}
                axisLine={false}
                width={58}
                tickFormatter={(v: number) => format(v)}
              />
              {gaps.map((gap) => (
                <ReferenceArea
                  key={gap.from}
                  x1={gap.from}
                  x2={gap.to}
                  fill="#eef1f6"
                  fillOpacity={0.8}
                  label={{
                    value: "keine Aufzeichnung",
                    fontSize: 10,
                    fill: "#5b6b86",
                  }}
                />
              ))}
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
                        const id = item.dataKey as StrategyId;
                        return (
                          <div key={id}>
                            <Dot id={id} /> {SERIES[id].short}{" "}
                            {format(Number(item.value))}
                          </div>
                        );
                      })}
                    </div>
                  ) : null
                }
              />
              {shown
                .filter((s) => s.curve.length > 0)
                .map((s) => (
                  <Line
                    key={s.id}
                    type="stepAfter"
                    dataKey={s.id}
                    name={SERIES[s.id].name}
                    stroke={SERIES[s.id].color}
                    strokeWidth={s.id === "M" ? 1.8 : 2.4}
                    strokeDasharray={s.id === "M" ? "4 5" : undefined}
                    dot={false}
                    activeDot={{ r: 4 }}
                    isAnimationActive={false}
                  >
                    <LabelList
                      dataKey={s.id}
                      content={({ index, x, y }) =>
                        index === rows.length - 1 ? (
                          <text
                            x={Number(x) + (s.id === "M" ? 17 : 6)}
                            y={Number(y) + 4}
                            fontSize={12}
                            fontWeight={700}
                            fill="#34445e"
                          >
                            {SERIES[s.id].letter}
                          </text>
                        ) : null
                      }
                    />
                  </Line>
                ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
      <footer>
        <small>
          {sample === "common"
            ? "Identische Fälle einschließlich Basis"
            : "Jeweils bewertbare Positionen, getrennt je Strategie"}
          {open > 0
            ? ` · ${open} offene Ausstiege nicht in der Kurve (Kurs nicht belegt)`
            : ""}
        </small>
        <small>
          {oneDay ? `${DATE.format(rows[0].at)} · ` : ""}
          {metric === "return" ? "Werte in Prozent" : "Werte in SOL"} ·
          hypothetisch
        </small>
      </footer>
    </section>
  );
}
