"use client";
import { duration, num, when } from "@/lib/cockpit";
import {
  EXIT_VARIANTS,
  type DataQuality,
  type QualityFigures,
} from "@/lib/data-quality";
import { code, FILTER_TEXT, share } from "@/lib/strategy";
import { useRead } from "../shell";
import type { Navigation } from "./area";
import { Box, Kept, Metric, Segments, Stat, Track } from "./parts";

// Data quality: how far the recording reaches, from a signal to a result that
// can be judged. A short subscription and a short span of trades are two
// different things and are shown apart.

type Ready = Extract<DataQuality, { available: true }>;
const PERIODS = ["24h", "7d", "14d", "30d"] as const;
const NEUTRAL = "#7d92b5";

export function QualityView({ nav }: { nav: Navigation }) {
  const period = PERIODS.find((p) => p === nav.filters.period) ?? "30d";
  const found = useRead<DataQuality>(
    `strategy-research/quality?period=${period}`,
  );
  return (
    <>
      <Segments
        label="Zeitraum der Datenqualität"
        value={period}
        options={PERIODS.map((p) => [p, FILTER_TEXT.period[p]] as const)}
        onChange={(next) => nav.set({ period: next })}
      />
      <Kept polled={found} what="Datenqualität">
        {(data) => <Quality data={data} nav={nav} />}
      </Kept>
    </>
  );
}

// The three strategies together: one signal of each is one signal.
export function totals(figures: QualityFigures): Record<string, number> {
  const sum: Record<string, number> = {};
  for (const variant of ["A2", "B3_60", "C"])
    for (const step of figures.funnel[variant]?.steps ?? [])
      sum[step.key] = (sum[step.key] ?? 0) + step.count;
  return sum;
}

function Quality({ data, nav }: { data: Ready; nav: Navigation }) {
  const { current: now, gap_names } = data;
  const d = now.durations;
  const sum = totals(now);
  const wanted = nav.extra("regel");
  const variant = EXIT_VARIANTS.find(([key]) => key === wanted)?.[0] ?? "A2";
  const steps = now.funnel[variant]?.steps ?? [];
  const signals = steps[0]?.count ?? 0;
  const pools = Object.entries(data.pools);
  return (
    <>
      <Box title="Überblick">
        <div className="sr-tiles">
          <Stat label="Märkte beobachtet" value={num(d.markets)} />
          <Stat
            label="Märkte sicherheitsgeprüft"
            value={num(now.security.markets)}
          />
          <Stat label="Signale (A, B, C)" value={num(sum.signals)} />
          <Stat label="Einstieg belegt" value={num(sum.entry)} />
          <Stat label="Ausstieg belegt" value={num(sum.exit)} />
          <Stat label="Verlauf vollständig" value={num(sum.complete)} />
          <Stat
            label="Abonnement je Markt, Median"
            value={duration(d.subscription_median)}
          />
          <Stat
            label="Erster bis letzter Trade, Median"
            value={duration(d.trade_span_median)}
          />
        </div>
        <p className="sr-muted">
          Ein Abonnement kann lange laufen, ohne dass gehandelt wird. Deshalb
          stehen beide Zeiten getrennt.
          {now.security.markets_live === 0
            ? " Alle Sicherheitsnachweise stammen aus früheren Pilotläufen, keiner aus dem laufenden Betrieb."
            : ` ${num(now.security.markets_live)} Märkte wurden im laufenden Betrieb geprüft.`}
          {data.live_since
            ? ` Abonnements werden seit ${when(data.live_since)} einzeln aufgezeichnet.`
            : ""}
        </p>
      </Box>
      <Box
        title="Vom Signal zum bewertbaren Fall"
        aside={
          <Segments
            label="Strategie"
            value={variant}
            options={EXIT_VARIANTS}
            onChange={(next) => nav.set({ regel: next === "A2" ? "" : next })}
          />
        }
      >
        {data.exits_frozen ? (
          steps.map((step) => (
            <div key={step.key}>
              <Metric
                label={step.name}
                hint={
                  Object.keys(step.lost).length
                    ? `ausgeschieden: ${Object.entries(step.lost)
                        .map(
                          ([key, count]) =>
                            `${gap_names[key] ?? code(key)} ${num(count)}`,
                        )
                        .join(", ")}`
                    : undefined
                }
                value={`${num(step.count)}${signals ? ` · ${share(step.count / signals, 0)}` : ""}`}
              />
              <Track part={step.count} whole={signals} color={NEUTRAL} />
            </div>
          ))
        ) : (
          <p className="sr-muted">
            Noch nicht berechnet: Der Exit-Vergleich ist nicht aktiviert.
          </p>
        )}
        <button
          type="button"
          className="sr-more-link"
          onClick={() => nav.open("exits")}
        >
          Exits vergleichen →
        </button>
      </Box>
      <div className="sr-duo">
        <Box title="Wie lange Märkte lückenlos beobachtet wurden">
          {data.horizons.map((seconds) => {
            const count = d.markets_reaching[String(seconds)] ?? 0;
            return (
              <div key={seconds}>
                <Metric
                  label={`mindestens ${seconds / 60} Minuten`}
                  value={`${num(count)} von ${num(d.markets)}`}
                />
                <Track part={count} whole={d.markets} color={NEUTRAL} />
              </div>
            );
          })}
        </Box>
        <Box title="Warum Beobachtungen enden">
          {Object.entries(d.end_reasons).map(([key, reason]) => (
            <Metric
              key={key}
              label={reason.name}
              hint={`Median ${duration(reason.median_seconds)}`}
              value={num(reason.watches)}
            />
          ))}
          <Metric
            label="Verbindung unterbrochen"
            hint={`${num(now.capture.reconnects)} neue Verbindungen`}
            value={duration(now.capture.outage_seconds)}
          />
        </Box>
      </div>
      <div className="sr-duo">
        <Box title="Was noch fehlt">
          <Metric
            label="Märkte ohne Sicherheitsmessung im Betrieb"
            value={`${num(Math.max(0, d.markets - now.security.markets_live))} von ${num(d.markets)}`}
          />
          <Metric
            label="Messungen mit unbekanntem Ergebnis"
            value={`${num(now.security.verdicts.UNKNOWN ?? 0)} von ${num(now.security.readings)}`}
          />
          <Metric
            label="PumpSwap-Pools mit belegtem Zustand"
            value={
              pools.length
                ? num(data.pools.POOL_STATE_VERIFIED ?? 0)
                : "keine Messung"
            }
          />
          {pools
            .filter(([key]) => key !== "POOL_STATE_VERIFIED")
            .map(([key, count]) => (
              <Metric
                key={key}
                label={`Pools: ${code(key)}`}
                value={num(count)}
              />
            ))}
          <div className="sr-note">
            <b>Sicherheitsmessung:</b>{" "}
            {data.activation.security.enabled ? "aktiv" : "nicht freigegeben"},
            höchstens {num(data.activation.security.day_credits)} Credits am
            Tag.
            <br />
            <b>Vertiefte Beobachtung und PumpSwap:</b>{" "}
            {data.activation.observation.enabled
              ? "aktiv"
              : "nicht freigegeben"}
            , höchstens {num(data.activation.observation.day_credits)} Credits
            am Tag.
          </div>
        </Box>
        <Change data={data} />
      </div>
    </>
  );
}

function perDay(value: number, figures: QualityFigures): string {
  return figures.hours > 0
    ? num(Math.round((value * 24) / figures.hours))
    : "–";
}

function Change({ data }: { data: Ready }) {
  if (!data.comparison)
    return (
      <Box title="Vorher und nachher">
        <p className="sr-muted">
          Die erweiterte Erfassung läuft noch nicht. Sobald sie freigegeben ist,
          stehen hier die Werte davor und danach getrennt. Sie werden nie
          zusammengerechnet.
        </p>
      </Box>
    );
  const { before, after } = data.comparison;
  const rows: [string, (f: QualityFigures) => string][] = [
    ["Zeitraum", (f) => `${num(Math.round(f.hours))} h`],
    ["Märkte je Tag", (f) => perDay(f.durations.markets, f)],
    [
      "Im Betrieb geprüfte Märkte je Tag",
      (f) => perDay(f.security.markets_live, f),
    ],
    ["Abonnement, Median", (f) => duration(f.durations.subscription_median)],
    ["Trade-Spanne, Median", (f) => duration(f.durations.trade_span_median)],
    [
      "Märkte über 5 Minuten",
      (f) => num(f.durations.markets_reaching["300"] ?? 0),
    ],
    [
      "Anteil belegter Ausstiege",
      (f) => {
        const sum = totals(f);
        return sum.signals ? share(sum.exit / sum.signals) : "–";
      },
    ],
  ];
  return (
    <Box title="Vorher und nachher">
      <div className="sr-scroll" tabIndex={0} aria-label="Vorher und nachher">
        <table>
          <caption className="ck-sr">
            Kennzahlen vor und nach der Erweiterung der Erfassung
          </caption>
          <thead>
            <tr>
              <th scope="col">Kennzahl</th>
              <th scope="col">Vorher</th>
              <th scope="col">Nachher</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(([name, value]) => (
              <tr key={name}>
                <th scope="row">{name}</th>
                <td>{value(before)}</td>
                <td>{value(after)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Box>
  );
}
