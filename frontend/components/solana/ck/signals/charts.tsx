"use client";
import { useMemo, useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { signed } from "@/lib/strategy";
import {
  decimal,
  span,
  STRATEGIES,
  STRATEGY,
  type Settled,
  type StrategyId,
  type Summary,
} from "@/lib/signals";
import { StrategyMark } from "./parts";

const TICK = { fill: "#5b6b86", fontSize: 11 };
type Pair = [number, number];

// The recorded course around a signal. Every point is a recorded trade: between
// two of them nothing was observed, so the line only steps, it never slopes.
export function Course({
  before,
  after,
  settled,
  baseAt,
  signalAt,
  compact = false,
}: {
  before: Pair[];
  after: Pair[];
  settled?: Settled;
  baseAt?: string;
  signalAt: string;
  compact?: boolean;
}) {
  const [at, setAt] = useState<number | null>(null);
  const start = Date.parse(signalAt);
  // `after` counts from the moment a follower could act.
  const shift = baseAt ? (Date.parse(baseAt) - start) / 1_000 : 0;
  const later: Pair[] = after.map(([x, y]) => [x + shift, y]);
  const points = [...before, ...(compact ? [] : later)];
  if (points.length < 2)
    return (
      <div className="sr-empty" data-testid="si-no-course">
        Kein aufgezeichneter Kursverlauf. Es wird keine Kurve gezeichnet.
      </div>
    );
  const [width, height] = compact ? [320, 110] : [680, 230];
  const left = compact ? 4 : 52;
  const top = 12;
  const bottom = compact ? 8 : 26;
  const xs = points.map(([x]) => x);
  const ys = [...points.map(([, y]) => y), 0];
  const x0 = Math.min(...xs, 0);
  const x1 = Math.max(...xs, 0) || 1;
  const y0 = Math.min(...ys);
  const y1 = Math.max(...ys);
  const pad = (y1 - y0) * 0.08 || 0.01;
  const X = (x: number) =>
    left + ((x - x0) / (x1 - x0 || 1)) * (width - left - 8);
  const Y = (y: number) =>
    top + ((y1 + pad - y) / (y1 - y0 + 2 * pad)) * (height - top - bottom);
  const line = (own: Pair[]) =>
    own
      .map(([x, y], i) =>
        i === 0
          ? `M${X(x).toFixed(1)} ${Y(y).toFixed(1)}`
          : `H${X(x).toFixed(1)}V${Y(y).toFixed(1)}`,
      )
      .join("");
  const seconds = (moment: string | null) =>
    moment === null ? null : (Date.parse(moment) - start) / 1_000;
  const marks = compact
    ? []
    : ([
        ["Einstieg", seconds(settled?.entry_at ?? null)],
        ["Ausstieg", seconds(settled?.exit_at ?? null)],
      ] as const);
  const hover = at === null ? null : points[at];
  return (
    <figure className="si-course" data-compact={compact ? "" : undefined}>
      <svg
        viewBox={`0 0 ${width} ${height}`}
        role="img"
        aria-label={`Aufgezeichneter Kursverlauf relativ zum Signal: ${before.length} Trades davor${compact ? "" : `, ${after.length} danach`}`}
        onPointerLeave={() => setAt(null)}
        onPointerMove={(event) => {
          const box = event.currentTarget.getBoundingClientRect();
          const x = ((event.clientX - box.left) / (box.width || 1)) * width;
          let best = 0;
          points.forEach(([p], i) => {
            if (Math.abs(X(p) - x) < Math.abs(X(points[best][0]) - x)) best = i;
          });
          setAt(best);
        }}
      >
        {compact ? null : (
          <>
            <rect
              x={X(0)}
              y={top}
              width={Math.max(0, width - 8 - X(0))}
              height={height - top - bottom}
              className="si-after"
            />
            {[y0, 0, y1]
              .filter(
                (v, i, all) =>
                  all.findIndex((w) => Math.abs(Y(w) - Y(v)) < 14) === i,
              )
              .map((v) => (
                <g key={v}>
                  <line
                    x1={left}
                    x2={width - 8}
                    y1={Y(v)}
                    y2={Y(v)}
                    className="si-grid"
                  />
                  <text x={left - 6} y={Y(v) + 4} textAnchor="end">
                    {decimal(v * 100, 0)} %
                  </text>
                </g>
              ))}
            <text x={left} y={height - 8}>
              {span(-x0)} vorher
            </text>
            <text x={width - 8} y={height - 8} textAnchor="end">
              {span(x1)} nachher
            </text>
          </>
        )}
        <path d={line(before)} className="si-line-before" />
        {compact ? null : (
          <path
            d={line([before[before.length - 1] ?? later[0], ...later])}
            className="si-line-after"
          />
        )}
        <line
          x1={X(0)}
          x2={X(0)}
          y1={top - 6}
          y2={height - bottom}
          className="si-signal-line"
        />
        <circle
          cx={X(0)}
          cy={Y(before[before.length - 1]?.[1] ?? 0)}
          r={4}
          className="si-signal-dot"
        />
        {marks.map(([name, x]) =>
          x === null || x > x1 || x < x0 ? null : (
            <g key={name} className="si-trade-mark">
              <line x1={X(x)} x2={X(x)} y1={top} y2={height - bottom} />
              <text
                x={X(x) + (name === "Einstieg" ? -4 : 4)}
                y={name === "Einstieg" ? top + 10 : top + 24}
                textAnchor={name === "Einstieg" ? "end" : "start"}
              >
                {name}
              </text>
            </g>
          ),
        )}
        {hover ? (
          <g>
            <line
              x1={X(hover[0])}
              x2={X(hover[0])}
              y1={top}
              y2={height - bottom}
              className="si-hair"
            />
            <circle
              cx={X(hover[0])}
              cy={Y(hover[1])}
              r={3.5}
              className="si-hover"
            />
          </g>
        ) : null}
      </svg>
      <figcaption>
        {hover ? (
          <>
            <b>{decimal(hover[1] * 100, 1)} %</b> gegenüber dem Signal,{" "}
            {hover[0] < 0
              ? `${span(-hover[0])} davor`
              : `${span(hover[0])} danach`}
          </>
        ) : compact ? (
          `Stunde vor dem Signal, ${before.length} aufgezeichnete Trades`
        ) : (
          "Weiß: vor dem Signal bekannt. Blau hinterlegt: danach, für die Entscheidung nicht verwendet."
        )}
      </figcaption>
    </figure>
  );
}

const DAY = new Intl.DateTimeFormat("de-DE", {
  timeZone: "Europe/Berlin",
  day: "2-digit",
  month: "2-digit",
});
const TIME = new Intl.DateTimeFormat("de-DE", {
  timeZone: "Europe/Berlin",
  day: "2-digit",
  month: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
});

type Curves = Partial<Record<StrategyId, Summary>>;
type CurveRow = { at: number } & Partial<Record<StrategyId, number>>;

export function curveRows(
  curves: Curves,
  value: "net" | "drawdown",
): CurveRow[] {
  const rows = new Map<number, CurveRow>();
  for (const id of STRATEGIES)
    for (const point of curves[id]?.curve ?? []) {
      const at = Date.parse(point.at);
      const row = rows.get(at) ?? { at };
      row[id] = point[value];
      rows.set(at, row);
    }
  const sorted = [...rows.values()].sort((a, b) => a.at - b.at);
  // A result stays until the next exit of the same strategy.
  const last: Partial<Record<StrategyId, number>> = {};
  return sorted.map((row) => {
    for (const id of STRATEGIES)
      if (row[id] === undefined) {
        if (last[id] !== undefined) row[id] = last[id];
      } else last[id] = row[id];
    return row;
  });
}

export function Curves({
  curves,
  value,
}: {
  curves: Curves;
  value: "net" | "drawdown";
}) {
  const rows = useMemo(() => curveRows(curves, value), [curves, value]);
  const shown = STRATEGIES.filter((id) => (curves[id]?.curve ?? []).length > 0);
  if (rows.length === 0)
    return (
      <div className="sr-empty">
        Keine belegten Ausstiege im Zeitraum. Es wird keine Kurve gezeichnet.
      </div>
    );
  return (
    <>
      <div className="si-legend">
        {shown.map((id) => (
          <span key={id}>
            <StrategyMark id={id} /> {STRATEGY[id].name}
          </span>
        ))}
      </div>
      <div className="si-plot">
        <ResponsiveContainer
          width="100%"
          height="100%"
          minWidth={0}
          initialDimension={{ width: 600, height: 230 }}
        >
          <LineChart
            data={rows}
            margin={{ top: 8, right: 12, bottom: 0, left: 0 }}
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
              tickFormatter={(at: number) => DAY.format(at)}
            />
            <YAxis
              tick={TICK}
              tickLine={false}
              axisLine={false}
              width={58}
              tickFormatter={(v: number) => signed(v, 2)}
            />
            <ReferenceLine y={0} stroke="#9eadc3" strokeDasharray="4 4" />
            <Tooltip
              isAnimationActive={false}
              cursor={{ stroke: "#8396af", strokeDasharray: "2 3" }}
              content={({ active, payload, label }) =>
                active && payload?.length ? (
                  <div className="sr-tip">
                    <b>{TIME.format(Number(label))} Uhr</b>
                    {payload.map((item) => (
                      <div key={String(item.dataKey)}>
                        {signed(Number(item.value), 4)} SOL ·{" "}
                        {String(item.dataKey)}
                      </div>
                    ))}
                  </div>
                ) : null
              }
            />
            {shown.map((id) => (
              <Line
                key={id}
                type="stepAfter"
                dataKey={id}
                stroke={STRATEGY[id].color}
                strokeWidth={2}
                dot={false}
                activeDot={{ r: 4 }}
                isAnimationActive={false}
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </div>
    </>
  );
}

export function Distribution({
  rows,
  color,
}: {
  rows: { label: string; count: number }[];
  color: string;
}) {
  if (rows.every((row) => row.count === 0))
    return <div className="sr-empty">Keine belegten Ergebnisse.</div>;
  return (
    <div className="si-plot" data-small="">
      <ResponsiveContainer
        width="100%"
        height="100%"
        minWidth={0}
        initialDimension={{ width: 500, height: 190 }}
      >
        <BarChart
          data={rows}
          margin={{ top: 8, right: 4, bottom: 0, left: 0 }}
          barCategoryGap={2}
        >
          <CartesianGrid stroke="#e9edf4" vertical={false} />
          <XAxis
            dataKey="label"
            tick={{ ...TICK, fontSize: 10 }}
            tickLine={false}
            axisLine={false}
            interval="preserveStartEnd"
          />
          <YAxis
            tick={TICK}
            tickLine={false}
            axisLine={false}
            width={30}
            allowDecimals={false}
          />
          <Tooltip
            isAnimationActive={false}
            cursor={{ fill: "#eef3fd" }}
            content={({ active, payload, label }) =>
              active && payload?.length ? (
                <div className="sr-tip">
                  <b>{Number(payload[0].value)} Positionen</b>
                  <div>{String(label)}</div>
                </div>
              ) : null
            }
          />
          <Bar
            dataKey="count"
            fill={color}
            radius={[4, 4, 0, 0]}
            maxBarSize={36}
            isAnimationActive={false}
          />
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
