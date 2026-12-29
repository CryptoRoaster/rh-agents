"use client";
import { useMemo, useState } from "react";
import {
  Area,
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  ReferenceArea,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import {
  chartRows,
  compact,
  count,
  hoursOf,
  moment,
  PERIOD_TEXT,
  PERIODS,
  price,
  sols,
  dollars,
  STATE_TEXT,
  type Basis,
  type MarketRow,
  type Period,
  type Series,
  type StepState,
} from "@/lib/market";
import { DATE, TIME } from "../strategy/charts";
import { Segments } from "../strategy/parts";
import { Live } from "./parts";
import { useKept } from "./use-kept";

type Measure = "price" | "liquidity" | "volume";
const MEASURES = [
  ["price", "Kurs"],
  ["liquidity", "Liquidität"],
  ["volume", "Volumen"],
] as const;
const BLUE = "#2563eb";
const DAY = 86_400_000;

type Ready = Extract<Series, { available: true }>;
export type Row = ReturnType<typeof chartRows>[number];

// Neighbouring steps nobody observed become one named gap.
export function gapsOf(rows: Row[], step: number) {
  const found: { from: number; to: number }[] = [];
  for (const row of rows) {
    if (row.state !== "UNOBSERVED") continue;
    const open = found.at(-1);
    if (open && open.to === row.at) open.to = row.at + step;
    else found.push({ from: row.at, to: row.at + step });
  }
  return found;
}

function Plot({
  data,
  measure,
  usd,
  quote,
}: {
  data: Ready;
  measure: Measure;
  usd: boolean;
  quote: string;
}) {
  const rows = useMemo(
    () => chartRows(data.points, measure, usd),
    [data, measure, usd],
  );
  const step = data.step_seconds * 1_000;
  const gaps = useMemo(() => gapsOf(rows, step), [rows, step]);
  const known = rows.filter((r) => r.value !== null);
  const unit = usd && measure !== "liquidity" ? "$" : quote;
  const format = (value: number) =>
    measure === "price"
      ? price(value, unit)
      : unit === "$"
        ? dollars(value)
        : sols(value, quote);
  if (known.length === 0)
    return (
      <div className="mi-map-empty" role="status">
        <strong>Keine belegten Werte in diesem Zeitraum.</strong>
        <span>
          Nicht beobachtete Zeit wird nicht als Null gezeichnet. Ein längerer
          Zeitraum oder „Zuletzt beobachtet“ zeigt frühere Werte.
        </span>
      </div>
    );
  const values = known.map((r) => r.value!);
  const high = Math.max(...values);
  const low = Math.min(...values);
  const room = (high - low || high || 1) * 0.08;
  const range: [number, number] = [Math.max(0, low - room), high + room];
  const start = Date.parse(data.start);
  const end = Date.parse(data.end);
  const axes = (
    <>
      <CartesianGrid stroke="#e9edf4" vertical={false} />
      {gaps.map((gap) => (
        <ReferenceArea
          key={gap.from}
          x1={gap.from}
          x2={gap.to}
          fill="#eef1f6"
          fillOpacity={0.9}
          ifOverflow="hidden"
        />
      ))}
      <XAxis
        dataKey="at"
        type="number"
        scale="time"
        domain={[start, end]}
        tick={{ fill: "#5b6b86", fontSize: 11 }}
        tickLine={false}
        axisLine={false}
        minTickGap={44}
        tickFormatter={(at: number) =>
          end - start > DAY ? DATE.format(at) : TIME.format(at)
        }
      />
      <YAxis
        orientation="right"
        width={measure === "price" ? 96 : 74}
        domain={measure === "volume" ? [0, "auto"] : range}
        tick={{ fill: "#5b6b86", fontSize: 11 }}
        tickLine={false}
        axisLine={false}
        tickFormatter={(v: number) =>
          measure === "price"
            ? price(v, "").trim()
            : `${unit === "$" ? "$" : ""}${compact(v)}`
        }
      />
      <Tooltip
        isAnimationActive={false}
        cursor={{ stroke: "#8396af", strokeDasharray: "2 3", fill: "#e8eef8" }}
        content={({ active, payload }) => {
          const row = payload?.[0]?.payload as Row | undefined;
          return active && row && row.value !== null ? (
            <div className="sr-tip">
              <b>
                {row.partial ? "≥ " : ""}
                {format(row.value)}
              </b>
              <div>{moment(new Date(row.at).toISOString())} Uhr</div>
              <div>
                {STATE_TEXT[row.state]}
                {row.partial ? ", teilweise beobachtet" : ""}
                {row.trades ? `, ${count(row.trades)} Trades` : ""}
              </div>
            </div>
          ) : null;
        }}
      />
    </>
  );
  const margin = { top: 10, right: 0, bottom: 0, left: 4 };
  return (
    <>
      <div className="mi-plot" data-testid="mi-plot">
        <ResponsiveContainer
          width="100%"
          height="100%"
          minWidth={0}
          initialDimension={{ width: 620, height: 210 }}
        >
          {measure === "volume" ? (
            <BarChart data={rows} margin={margin}>
              {axes}
              <Bar
                dataKey="value"
                fill={BLUE}
                maxBarSize={14}
                minPointSize={2}
                radius={[3, 3, 0, 0]}
                isAnimationActive={false}
              />
            </BarChart>
          ) : (
            <ComposedChart data={rows} margin={margin}>
              <defs>
                <linearGradient id="mi-fill" x2="0" y2="1">
                  <stop stopColor={BLUE} stopOpacity=".2" />
                  <stop offset="1" stopColor={BLUE} stopOpacity="0" />
                </linearGradient>
              </defs>
              {axes}
              <Area
                type="linear"
                dataKey="value"
                stroke={BLUE}
                strokeWidth={2}
                fill="url(#mi-fill)"
                connectNulls={false}
                // A value between two gaps has no line: only its dot shows it.
                dot={({ cx, cy, index }) =>
                  rows[index]?.value !== null &&
                  (rows[index - 1]?.value ?? null) === null &&
                  (rows[index + 1]?.value ?? null) === null ? (
                    <circle key={index} cx={cx} cy={cy} r={4} fill={BLUE} />
                  ) : (
                    <g key={index} />
                  )
                }
                activeDot={{ r: 4 }}
                isAnimationActive={false}
              />
            </ComposedChart>
          )}
        </ResponsiveContainer>
      </div>
      <p className="mi-foot">
        {unit === "$" ? "In USD" : `In ${quote}`} ·{" "}
        {gaps.length ? "Grau hinterlegt: nicht beobachtet · " : ""}
        {data.step_seconds >= 3_600
          ? `${data.step_seconds / 3_600} Std.`
          : `${data.step_seconds / 60} Min.`}{" "}
        je Punkt
        {measure === "liquidity"
          ? " · Kurve: echte Reserve, Pool: beide Seiten zusammen"
          : ""}
      </p>
      <details className="mi-more">
        <summary>Werte als Tabelle ({count(known.length)})</summary>
        <div className="mi-scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Zeit</th>
                <th scope="col">Wert</th>
                <th scope="col">Trades</th>
                <th scope="col">Beleg</th>
              </tr>
            </thead>
            <tbody>
              {known.map((row) => (
                <tr key={row.at}>
                  <td>{moment(new Date(row.at).toISOString())}</td>
                  <td>
                    {row.partial ? "≥ " : ""}
                    {format(row.value!)}
                  </td>
                  <td>{count(row.trades)}</td>
                  <td>
                    {STATE_TEXT[row.state]}
                    {row.partial ? ", teilweise beobachtet" : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </>
  );
}

export function Charts({ row, anchor }: { row: MarketRow; anchor: Basis }) {
  const [measure, setMeasure] = useState<Measure>("price");
  const [period, setPeriod] = useState<Period>("1h");
  const { polled, kept } = useKept<Series>(
    `market-intelligence/market/${row.mint}/series?period=${period}&anchor=${anchor}`,
    60_000,
  );
  return (
    <>
      <div className="mi-bar">
        <Segments
          label="Messwert"
          options={MEASURES}
          value={measure}
          onChange={setMeasure}
        />
        <Segments
          label="Zeitraum"
          options={PERIODS.map((p) => [p, PERIOD_TEXT[p]] as const)}
          value={period}
          onChange={setPeriod}
        />
      </div>
      <Live polled={polled} kept={kept} what="Kursverlauf">
        {(data) => (
          <Plot
            data={data}
            measure={measure}
            // One unit for the whole curve: USD only where every value has it.
            usd={data.points.every((p) =>
              measure === "volume"
                ? !p.volume || p.volume_usd !== null
                : p.price === null || p.price_usd !== null,
            )}
            quote={row.quote ?? "SOL"}
          />
        )}
      </Live>
    </>
  );
}

function Fields({
  states,
  label,
  end,
  step,
}: {
  states: StepState[];
  label: string;
  end: number;
  step: number;
}) {
  const active = states.filter((s) => s === "ACTIVE").length;
  const open = states.filter(
    (s) => s === "UNOBSERVED" || s === "PARTIAL",
  ).length;
  return (
    <div
      className="mi-fields"
      role="img"
      aria-label={`${label}: ${active} von ${states.length} mit Handel, ${open} nicht oder nur teilweise beobachtet`}
      style={{ "--n": states.length } as React.CSSProperties}
    >
      {states.map((state, i) => (
        <i
          key={i}
          data-state={state}
          title={`${TIME.format(end - (states.length - i) * step)} Uhr: ${STATE_TEXT[state]}`}
        />
      ))}
    </div>
  );
}

const NO_GAP: StepState[] = ["ACTIVE", "SILENT", "PARTIAL", "UNOBSERVED"];
export function Activity({ mint, anchor }: { mint: string; anchor: Basis }) {
  const { polled, kept } = useKept<Series>(
    `market-intelligence/market/${mint}/series?period=24h&anchor=${anchor}`,
    60_000,
  );
  return (
    <Live polled={polled} kept={kept} what="Handelsaktivität">
      {(data) => {
        const end = Date.parse(data.end);
        return (
          <>
            <div className="mi-line">
              <h3>Handelsaktivität</h3>
              <small>Stunde bis {moment(data.end)} Uhr · 5 Min. je Feld</small>
            </div>
            <Fields
              label="Letzte zwölf 5-Minuten-Intervalle"
              states={data.points.slice(-12).map((p) => p.state)}
              end={end}
              step={300_000}
            />
            <div className="mi-line">
              <h3>Aktivität über 24 Stunden</h3>
              <small>1 Stunde je Feld</small>
            </div>
            <Fields
              label="24 Stunden"
              states={hoursOf(data.points)}
              end={end}
              step={3_600_000}
            />
            <div className="mi-legend">
              {[...NO_GAP, "BEFORE_START" as const].map((state) => (
                <span key={state}>
                  <i data-state={state} aria-hidden="true" />
                  {STATE_TEXT[state]}
                </span>
              ))}
            </div>
          </>
        );
      }}
    </Live>
  );
}
