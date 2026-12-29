"use client";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ageGroup,
  CHECK_TEXT,
  compact,
  count,
  dollars,
  moment,
  sols,
  title,
  type AgeGroup,
  type Basis,
  type Check,
  type MapPoint,
  type MarketMapData,
  type Unit,
} from "@/lib/market";

// Liquidity (log) against active 5-minute intervals. A market without one of the two
// values has no place here: it is counted below the map, never drawn at zero.

export type Colouring = "age" | "check";
type Ready = Extract<MarketMapData, { available: true }>;

const AGES: Record<AgeGroup, { text: string; color: string }> = {
  young: { text: "Unter 1 Std.", color: "#8a35c8" },
  day: { text: "1–24 Std.", color: "#2f8df0" },
  older: { text: "Ab 24 Std.", color: "#0a8f74" },
  unknown: { text: "Alter unbekannt", color: "#7b8aa3" },
};
const CHECKS: Record<Check, { text: string; color: string }> = {
  PASSED: { text: CHECK_TEXT.PASSED, color: "#0a9478" },
  OPEN: { text: "Offen oder abgelaufen", color: "#d98a1c" },
  EXPIRED: { text: "Offen oder abgelaufen", color: "#d98a1c" },
  WARNING: { text: CHECK_TEXT.WARNING, color: "#d8475f" },
};
const TOP = 16;
const BOTTOM = 26;
const LEFT = 30;
const RIGHT = 14;

const style = (point: MapPoint, colouring: Colouring) =>
  colouring === "age" ? AGES[ageGroup(point.age_band)] : CHECKS[point.check];

export function domainOf(points: MapPoint[], unit: Unit): [number, number] {
  const base: [number, number] = unit === "usd" ? [5_000, 2_000_000] : [1, 500];
  const values = points.map((p) => p.x);
  return [
    Math.min(base[0], ...values.map((v) => v * 0.8)),
    Math.max(base[1], ...values.map((v) => v * 1.25)),
  ];
}

export function ticksOf([low, high]: [number, number], narrow: boolean) {
  const found: number[] = [];
  const steps = Math.log10(high / low) > 4 || narrow ? [1] : [1, 5];
  for (let e = Math.floor(Math.log10(low)); e <= Math.log10(high); e += 1)
    for (const step of steps) {
      const value = step * 10 ** e;
      if (value >= low && value <= high) found.push(value);
    }
  return found;
}

export function MarketMap({
  data,
  colouring,
  onOpen,
}: {
  data: Ready;
  colouring: Colouring;
  onOpen: (mint: string) => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(720);
  const [active, setActive] = useState<string | null>(null);
  useEffect(() => {
    const element = box.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) =>
      setWidth(Math.max(260, Math.round(entry.contentRect.width))),
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const height = width < 520 ? 230 : 250;
  const { unit, points } = data;
  const domain = useMemo(() => domainOf(points, unit), [points, unit]);
  const x = (value: number) =>
    LEFT +
    (Math.log(value / domain[0]) / Math.log(domain[1] / domain[0])) *
      (width - LEFT - RIGHT);
  const y = (value: number) =>
    TOP + ((12 - value) / 12) * (height - TOP - BOTTOM);
  const largest = Math.max(...points.map((p) => p.size ?? 0), 0);
  // Area, not radius, follows the volume. No volume: the smallest mark, hollow.
  const radius = (p: MapPoint) =>
    largest > 0 && p.size ? 5 + 10 * Math.sqrt(p.size / largest) : 4.5;
  const placed = points
    .map((p) => ({ p, cx: x(p.x), cy: y(p.y), r: radius(p) }))
    .sort((a, b) => b.r - a.r || a.p.mint.localeCompare(b.p.mint));
  // Keyboard: left and right walk the markets by liquidity.
  const order = [...placed].sort((a, b) => a.cx - b.cx || a.cy - b.cy);
  const current = placed.find((item) => item.p.mint === active) ?? null;
  const near = current
    ? placed.filter((o) => Math.hypot(o.cx - current.cx, o.cy - current.cy) < 9)
        .length - 1
    : 0;

  const nearest = (event: React.PointerEvent | React.MouseEvent) => {
    const frame = box.current?.getBoundingClientRect();
    if (!frame) return null;
    const px = event.clientX - frame.left;
    const py = event.clientY - frame.top;
    let best: (typeof placed)[number] | null = null;
    let distance = Infinity;
    for (const item of placed) {
      const d = Math.hypot(item.cx - px, item.cy - py) - item.r;
      if (d < distance) [best, distance] = [item, d];
    }
    return distance <= 14 ? best : null;
  };
  const walk = (event: React.KeyboardEvent) => {
    const at = order.findIndex((item) => item.p.mint === active);
    const next =
      event.key === "ArrowRight" || event.key === "ArrowUp"
        ? Math.min(order.length - 1, at + 1)
        : event.key === "ArrowLeft" || event.key === "ArrowDown"
          ? Math.max(0, at - 1)
          : event.key === "Home"
            ? 0
            : event.key === "End"
              ? order.length - 1
              : null;
    if (next !== null) {
      event.preventDefault();
      setActive(order[next].p.mint);
    } else if (event.key === "Enter" && active) onOpen(active);
    else if (event.key === "Escape") setActive(null);
  };
  const target = data.target;
  const legend = [
    ...new Map(
      points.map((p) => {
        const found = style(p, colouring);
        return [found.text, found] as const;
      }),
    ).values(),
  ];
  const known = Object.values(colouring === "age" ? AGES : CHECKS).filter(
    (item, i, all) =>
      all.findIndex((o) => o.text === item.text) === i &&
      (item !== AGES.unknown || legend.includes(item)),
  );

  if (points.length === 0)
    return (
      <div className="mi-map-empty" role="status">
        <strong>Kein Markt mit beiden Werten.</strong>
        <span>
          {unit === "usd"
            ? "Für keinen der gewählten Märkte ist die Liquidität in USD belegt."
            : data.basis === "now"
              ? "Keiner der gewählten Märkte wird gerade beobachtet. „Zuletzt beobachtet“ zeigt den letzten belegten Stand."
              : "Für keinen der gewählten Märkte liegen Liquidität und Aktivität vor."}
        </span>
      </div>
    );
  return (
    <>
      <div
        ref={box}
        className="mi-map"
        style={{ height }}
        role="application"
        aria-label={`Marktkarte mit ${points.length} Märkten. Pfeiltasten wechseln den Markt, Eingabe öffnet ihn.`}
        tabIndex={0}
        onKeyDown={walk}
        onFocus={(event) => {
          if (!active && event.currentTarget.matches(":focus-visible"))
            setActive(order[0].p.mint);
        }}
        onBlur={() => setActive(null)}
        onPointerMove={(event) => {
          if (event.pointerType !== "touch")
            setActive(nearest(event)?.p.mint ?? null);
        }}
        onPointerLeave={(event) => {
          if (event.pointerType !== "touch") setActive(null);
        }}
        onClick={(event) => {
          const found = nearest(event);
          if (!found) return setActive(null);
          // Touch has no hover: the first tap names the market, the second opens it.
          const touch =
            (event.nativeEvent as PointerEvent).pointerType === "touch";
          if (touch && active !== found.p.mint) setActive(found.p.mint);
          else onOpen(found.p.mint);
        }}
      >
        <svg width={width} height={height} aria-hidden="true">
          {target ? (
            <rect
              className="mi-target"
              x={x(target.liquidity)}
              y={TOP - 12}
              width={Math.max(0, width - RIGHT - x(target.liquidity))}
              height={y(target.steps) - TOP + 12}
              rx={6}
            />
          ) : null}
          {[0, 3, 6, 9, 12].map((step) => (
            <g key={step}>
              <line
                className="mi-grid"
                x1={LEFT}
                x2={width - RIGHT}
                y1={y(step)}
                y2={y(step)}
              />
              <text x={LEFT - 10} y={y(step) + 4} textAnchor="end">
                {step}
              </text>
            </g>
          ))}
          {ticksOf(domain, width < 520).map((value) => (
            <text key={value} x={x(value)} y={height - 5} textAnchor="middle">
              {compact(value)}
            </text>
          ))}
          {placed.map(({ p, cx, cy, r }) => (
            <circle
              key={p.mint}
              data-mint={p.mint}
              cx={cx}
              cy={cy}
              r={r}
              fill={p.size === null ? "#fff" : style(p, colouring).color}
              stroke={p.size === null ? style(p, colouring).color : "#fff"}
              strokeWidth={p.size === null ? 2 : 1.5}
              opacity={active && active !== p.mint ? 0.55 : 0.88}
            />
          ))}
          {current ? (
            <circle
              className="mi-ring"
              cx={current.cx}
              cy={current.cy}
              r={current.r + 4}
            />
          ) : null}
        </svg>
        {current ? (
          <div
            className="mi-tip"
            role="status"
            {...tipPlace(current.cx, current.cy, current.r, width, height)}
          >
            <b>{title(current.p)}</b>
            <span>
              <strong>
                {unit === "usd" ? dollars(current.p.x) : sols(current.p.x)}
              </strong>{" "}
              Liquidität, {moment(current.p.liquidity_at)}
            </span>
            <span>
              <strong>
                {current.p.unknown ? "mindestens " : ""}
                {current.p.y} von 12
              </strong>{" "}
              Intervallen aktiv
              {current.p.unknown ? `, ${current.p.unknown} nicht belegt` : ""}
            </span>
            <span>
              {current.p.size === null ? (
                "Volumen nicht belegt"
              ) : (
                <>
                  <strong>
                    {current.p.unknown ? "≥ " : ""}
                    {unit === "usd"
                      ? dollars(current.p.size)
                      : sols(current.p.size)}
                  </strong>{" "}
                  Volumen
                </>
              )}
            </span>
            <span>
              Prüfung: {CHECK_TEXT[current.p.check]} · Aktivität bis{" "}
              {moment(current.p.at)}
            </span>
            {near > 0 ? (
              <span>
                {near} weitere an dieser Stelle (Pfeiltasten wechseln)
              </span>
            ) : null}
          </div>
        ) : null}
      </div>
      <div className="mi-legend">
        {known.map((item) => (
          <span key={item.text}>
            <i style={{ background: item.color }} aria-hidden="true" />
            {item.text}
          </span>
        ))}
        <span className="mi-legend-end">
          Größe nach Volumen, hohl: nicht belegt
        </span>
      </div>
    </>
  );
}

const TIP_WIDTH = 230; // as in market.css
const TIP_GAP = 18;

// Beside the point where there is room, otherwise above or below it: never outside
// the map, which would widen the page on a phone.
export function tipPlace(
  cx: number,
  cy: number,
  r: number,
  width: number,
  height: number,
): { "data-side": string; style: { left: number; top: number } } {
  const room = TIP_WIDTH + TIP_GAP;
  const left = cx > width / 2;
  if (left ? cx >= room : cx + room <= width)
    return {
      "data-side": left ? "left" : "right",
      style: { left: cx, top: Math.min(Math.max(cy, 60), height - 60) },
    };
  const below = cy < height / 2;
  return {
    "data-side": below ? "below" : "above",
    style: {
      left: Math.max(0, Math.min(cx - TIP_WIDTH / 2, width - TIP_WIDTH)),
      top: below ? cy + r + 10 : cy - r - 10,
    },
  };
}

export function MapFacts({ data }: { data: Ready }) {
  const basis: Record<Basis, string> = {
    now: "der letzten Stunde",
    seen: "der zuletzt beobachteten Stunde",
  };
  return (
    <p className="mi-foot">
      {count(data.with_position)} von {count(data.total)} Märkten haben beide
      Werte {basis[data.basis]}
      {data.shown < data.with_position
        ? `, gezeigt werden die ${count(data.shown)} liquidesten`
        : ""}
      . {count(data.without_position)} ohne Beleg stehen nicht auf der Karte.
    </p>
  );
}
