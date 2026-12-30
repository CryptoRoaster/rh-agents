"use client";
import { useMemo } from "react";
import { ArrowRight } from "lucide-react";
import { signedShare, sol } from "@/lib/strategy";
import {
  COLUMN,
  COLUMNS,
  decimal,
  captions,
  place,
  signalPath,
  since,
  span,
  STRATEGY,
  tokenName,
  type Answer,
  type Detail,
  type Item,
  type Radar as RadarData,
} from "@/lib/signals";
import { Box } from "../strategy/parts";
import { Course } from "./charts";
import {
  Amount,
  Kept,
  Mark,
  Row,
  StateBadge,
  StrategyText,
  useLive,
  WatchButton,
  type Nav,
} from "./parts";

const R = 205;
const LABELS = 12;

export const VENUE: Record<string, string> = {
  PUMP_CURVE: "Pump.fun Bonding Curve",
  PUMP_AMM: "PumpSwap",
};

export function RadarView({
  data,
  nav,
  now,
}: {
  data: RadarData;
  nav: Nav;
  now: number;
}) {
  const points = useMemo(() => place(data.items, R), [data.items]);
  const picked =
    data.items.find((item) => item.key === nav.picked) ?? data.items[0];
  const names = useMemo(() => {
    const first = points.filter((point) => point.item.key === picked?.key);
    return captions([...first, ...points], tokenName, LABELS, 244);
  }, [points, picked]);
  if (!picked)
    return (
      <Box title="Signal-Radar">
        <div className="sr-empty">Kein Signal passt zu dieser Auswahl.</div>
      </Box>
    );
  const pick = (item: Item) => nav.set({ punkt: item.key });
  const used = new Set(data.items.map((item) => item.column));
  return (
    <div className="si-pair">
      <section className="sr-box si-radar-box" aria-labelledby="si-radar-title">
        <header>
          <h2 id="si-radar-title">Signal-Radar</h2>
          <span className="sr-muted">
            {data.items.length} von {data.total}
            {data.hidden > 0
              ? ` · ${data.hidden} mit niedrigerer Priorität ausgeblendet`
              : ""}
          </span>
        </header>
        <svg
          className="si-radar"
          viewBox="-250 -232 500 464"
          role="group"
          aria-label="Signale nach Beobachtungspriorität"
        >
          <rect
            x={-250}
            y={-232}
            width={500}
            height={464}
            rx={14}
            className="si-radar-ground"
          />
          {[0.25, 0.5, 0.75, 1].map((share) => (
            <circle key={share} r={R * share} className="si-radar-ring" />
          ))}
          <path d={`M${-R} 0H${R}M0 ${-R}V${R}`} className="si-radar-axis" />
          <circle r={4} className="si-radar-centre" />
          <circle r={10} className="si-radar-centre-ring" />
          {/* In order of priority, so the Tab key meets the highest first. */}
          {points.map(({ item, x, y }) => {
            const chosen = item.key === picked.key;
            const side = names.get(item.key);
            const column = COLUMN[item.column];
            return (
              <g
                key={item.key}
                transform={`translate(${x.toFixed(1)} ${y.toFixed(1)})`}
                className="si-point"
                role="button"
                tabIndex={0}
                aria-pressed={chosen}
                aria-label={`${tokenName(item)}, Strategie ${item.strategy}, ${item.state_name}, Priorität ${decimal(item.priority, 0)}`}
                onClick={() => pick(item)}
                onDoubleClick={() => nav.set({ signal: item.key }, true)}
                onKeyDown={(event) => {
                  if (event.key !== "Enter" && event.key !== " ") return;
                  event.preventDefault();
                  if (chosen && event.key === "Enter")
                    nav.set({ signal: item.key }, true);
                  else pick(item);
                }}
              >
                <title>{`${tokenName(item)} · ${item.strategy} · ${item.state_name} · Priorität ${decimal(item.priority, 0)}`}</title>
                <circle r={13} className="si-hit" />
                {chosen ? <circle r={12} className="si-chosen" /> : null}
                <Mark shape={column.shape} color={column.radar} />
                {side ? (
                  <text
                    x={(side === "end" ? -1 : 1) * (chosen ? 17 : 13)}
                    y={4}
                    textAnchor={side}
                  >
                    {tokenName(item)}
                  </text>
                ) : null}
              </g>
            );
          })}
        </svg>
        <div className="si-legend" aria-label="Legende">
          {COLUMNS.filter((id) => used.has(id)).map((id) => (
            <span key={id}>
              <svg
                width="16"
                height="16"
                viewBox="-8 -8 16 16"
                className="si-key"
                aria-hidden="true"
              >
                <Mark
                  shape={COLUMN[id].shape}
                  color={COLUMN[id].radar}
                  size={4.5}
                />
              </svg>
              {COLUMN[id].name}
            </span>
          ))}
        </div>
        <p className="sr-muted">
          Je näher am Mittelpunkt, desto höher die Beobachtungspriorität.
          Richtung und Nachbarschaft bedeuten nichts, sie verhindern nur
          Überdeckung.
        </p>
      </section>
      <Preview item={picked} nav={nav} now={now} />
    </div>
  );
}

// The recorded course up to the signal as one number, with the time it covers.
export function priceChange(before: [number, number][]): string {
  const first = before[0];
  const last = before[before.length - 1];
  if (!first || !last || first[0] === last[0]) return "nicht belegt";
  return `${signedShare((1 + last[1]) / (1 + first[1]) - 1)} in ${span(last[0] - first[0])}`;
}

function Preview({ item, nav, now }: { item: Item; nav: Nav; now: number }) {
  const polled = useLive<Answer<Detail>>(signalPath(`signals/${item.key}`));
  return (
    <Box
      title={
        <span className="si-title">
          <WatchButton mint={item.mint} name={tokenName(item)} />
          {tokenName(item)}
        </span>
      }
      aside={<StateBadge column={item.column} text={item.state_name} />}
    >
      <div data-testid="si-preview" className="si-preview">
        <p className="sr-mono sr-break sr-muted">{item.mint}</p>
        <Kept<Detail> polled={polled} what="Vorschau">
          {(detail) =>
            detail.signal.key !== item.key ? null : (
              <>
                <Course
                  before={detail.price_before}
                  after={[]}
                  signalAt={detail.signal.signal_at}
                  compact
                />
                <Row label="Kurs vor dem Signal">
                  {priceChange(detail.price_before)}
                </Row>
                <Row label="Handelsplatz">
                  {VENUE[detail.candidate.market.venue] ??
                    detail.candidate.market.venue}
                </Row>
              </>
            )
          }
        </Kept>
        <Row label="Strategie">
          <StrategyText id={item.strategy} />
        </Row>
        <Row label="Score">
          <b>{decimal(item.score)}</b> von {item.possible ?? "–"}
        </Row>
        <Row label="Token-Alter beim Signal">{span(item.age_seconds)}</Row>
        <Row label="Signal vor">{since(item.signal_at, now)}</Row>
        <Row label="Liquidität">{sol(item.liquidity, 2)} SOL</Row>
        <Row label="Unabhängige Wallet-Gruppen">
          {item.groups ?? "nicht verwendet"}
        </Row>
        <Row label="Vergleichsfälle">{item.cases}</Row>
        <Row label="Netto-Erwartungswert">
          <Amount value={item.expected} />
        </Row>
        <p className="si-reason">{item.reason_text}</p>
        <button
          type="button"
          className="si-primary"
          onClick={() => nav.set({ signal: item.key }, true)}
        >
          Signal im Detail ansehen <ArrowRight size={16} aria-hidden="true" />
        </button>
        <small>
          Hypothetisch, Strategie {item.strategy} (
          {STRATEGY[item.strategy].name}
          ). Keine Handelsfreigabe.
        </small>
      </div>
    </Box>
  );
}
