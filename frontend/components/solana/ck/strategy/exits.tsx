"use client";
import { useState } from "react";
import { duration, num, when } from "@/lib/cockpit";
import { isSolanaAddress } from "@/lib/solana";
import {
  EXIT_FAMILIES,
  EXIT_MARKETS,
  EXIT_METRICS,
  EXIT_SOURCES,
  EXIT_VARIANTS,
  EXIT_WARNINGS,
  type ExitCases,
  type ExitComparison,
  type ExitMetric,
  type ExitRow,
  exitValue,
} from "@/lib/data-quality";
import {
  code,
  ratio,
  share,
  signed,
  signedShare,
  sol,
  tone,
} from "@/lib/strategy";
import { useRead } from "../shell";
import type { Navigation } from "./area";
import { Curves, ExitColumns } from "./exit-charts";
import {
  Box,
  Choice,
  intervalText,
  Kept,
  Metric,
  Money,
  Pager,
  Segments,
  TokenButton,
  Track,
  WalletButton,
} from "./parts";

// The exit comparison: the same entries sold by different rules. It is a set of
// its own beside the frozen strategy research. All controls live in the URL.

type Ready = Extract<ExitComparison, { available: true }>;
const PAGE = 25;
const SAMPLES = [
  ["complete", "Identische Fälle"],
  ["all", "Alle Fälle"],
] as const;

// Four line colours, checked for colour vision deficiencies. A picked exit keeps
// its colour while others come and go.
const COLORS = ["#2b65ee", "#eb6834", "#009b83", "#8a5a00"];

export function useColors(codes: string[]): Record<string, string> {
  const [slots, setSlots] = useState<Record<string, number>>({});
  const known = Object.keys(slots);
  if (known.length !== codes.length || codes.some((c) => !(c in slots))) {
    const next: Record<string, number> = {};
    for (const c of codes) if (c in slots) next[c] = slots[c];
    for (const c of codes)
      next[c] ??= COLORS.findIndex((_, i) => !Object.values(next).includes(i));
    setSlots(next);
  }
  return Object.fromEntries(
    codes.map((c) => [c, COLORS[slots[c] ?? 0] ?? COLORS[0]]),
  );
}

function oneOf(value: string, known: Record<string, string>, other: string) {
  return value in known ? value : other;
}

function query(nav: Navigation) {
  const variant = nav.extra("regel");
  const lead = nav.extra("folgt");
  const { period, delay, size, cost, security, phase, market_phase } =
    nav.filters;
  return {
    variant: EXIT_VARIANTS.some(([key]) => key === variant) ? variant : "A2",
    period,
    delay,
    size,
    cost,
    security,
    phase,
    market_phase,
    sample: nav.extra("faelle") === "all" ? "all" : "complete",
    family: oneOf(nav.extra("familie"), EXIT_FAMILIES, "ALL"),
    market: oneOf(nav.extra("markt"), EXIT_MARKETS, "any"),
    evidence: oneOf(nav.extra("quelle"), EXIT_SOURCES, "any"),
    lead: isSolanaAddress(lead) ? lead : "",
    pick: /^[A-Z0-9_]+(,[A-Z0-9_]+){0,3}$/.test(nav.extra("exits"))
      ? nav.extra("exits")
      : "",
  };
}

function path(part: string, values: Record<string, string>) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(values))
    if (value !== "") search.set(key, value);
  return `strategy-research/${part}?${search}`;
}

export function ExitsView({ nav }: { nav: Navigation }) {
  const q = query(nav);
  const found = useRead<ExitComparison>(path("exits", q));
  const wanted = nav.extra("wert");
  const metric = (
    EXIT_METRICS.some(([key]) => key === wanted) ? wanted : "net"
  ) as ExitMetric;
  return (
    <>
      <p className="sr-muted">
        Dieselben Einstiege, mit verschiedenen Regeln verkauft. Rückblickende
        Rechnung auf aufgezeichneten Kursen, keine Handelsfreigabe.
      </p>
      <Filters nav={nav} q={q} />
      <Kept polled={found} what="Exit-Vergleich">
        {(data) => <Comparison data={data} nav={nav} q={q} metric={metric} />}
      </Kept>
    </>
  );
}

// --- filters ---------------------------------------------------------------------------------

function Pick({
  label,
  name,
  value,
  options,
  nav,
}: {
  label: string;
  name: string;
  value: string;
  options: Record<string, string>;
  nav: Navigation;
}) {
  const first = Object.keys(options)[0];
  return (
    <label>
      {label}
      <select
        value={value}
        onChange={(event) =>
          nav.set({
            [name]: event.target.value === first ? "" : event.target.value,
            seite: "",
          })
        }
      >
        {Object.entries(options).map(([key, text]) => (
          <option key={key} value={key}>
            {text}
          </option>
        ))}
      </select>
    </label>
  );
}

function Filters({ nav, q }: { nav: Navigation; q: ReturnType<typeof query> }) {
  return (
    <div
      className="sr-box sr-filters"
      role="group"
      aria-label="Filter des Exit-Vergleichs"
    >
      <Segments
        label="Strategie"
        value={q.variant}
        options={EXIT_VARIANTS}
        onChange={(next) =>
          nav.set({
            regel: next === "A2" ? "" : next,
            exits: "",
            folgt: "",
            seite: "",
          })
        }
      />
      <Segments
        label="Vergleichsfälle"
        value={q.sample}
        options={SAMPLES}
        onChange={(next) =>
          nav.set({ faelle: next === "all" ? "all" : "", seite: "" })
        }
      />
      <div className="sr-more">
        <Choice name="period" nav={nav} />
        <Choice name="delay" nav={nav} />
        <Choice name="size" nav={nav} />
        <Choice name="cost" nav={nav} />
        <Choice name="security" nav={nav} />
        <Pick
          label="Exit-Familie"
          name="familie"
          value={q.family}
          options={EXIT_FAMILIES}
          nav={nav}
        />
        <Choice name="market_phase" nav={nav} />
        <Pick
          label="Markt"
          name="markt"
          value={q.market}
          options={EXIT_MARKETS}
          nav={nav}
        />
        <Pick
          label="Datenqualität"
          name="quelle"
          value={q.evidence}
          options={EXIT_SOURCES}
          nav={nav}
        />
        <Choice name="phase" nav={nav} />
        <WalletFilter key={q.lead} nav={nav} value={q.lead} />
      </div>
    </div>
  );
}

function WalletFilter({ nav, value }: { nav: Navigation; value: string }) {
  const [text, setText] = useState(value);
  const wrong = text !== "" && !isSolanaAddress(text);
  return (
    <form
      className="sr-select"
      onSubmit={(event) => {
        event.preventDefault();
        if (!wrong) nav.set({ folgt: text, seite: "" });
      }}
    >
      <label>
        Wallet
        <input
          value={text}
          onChange={(event) => setText(event.target.value.trim())}
          placeholder="Adresse"
          aria-invalid={wrong}
          spellCheck={false}
          autoComplete="off"
        />
      </label>
      <button type="submit" disabled={wrong || text === value}>
        Anwenden
      </button>
      {value ? (
        <button type="button" onClick={() => nav.set({ folgt: "", seite: "" })}>
          Aufheben
        </button>
      ) : null}
    </form>
  );
}

// --- the comparison ------------------------------------------------------------------------------

function Comparison({
  data,
  nav,
  q,
  metric,
}: {
  data: Ready;
  nav: Navigation;
  q: ReturnType<typeof query>;
  metric: ExitMetric;
}) {
  const picked = Object.keys(data.curves);
  const colors = useColors(picked);
  const byCode = new Map(data.exits.map((row) => [row.code, row]));
  const toggle = (row: ExitRow) => {
    const next = picked.includes(row.code)
      ? picked.filter((c) => c !== row.code)
      : [...picked, row.code].slice(-data.options.max_picked);
    if (next.length) nav.set({ exits: next.join(","), seite: "" });
  };
  const family = (name: string) => data.exits.filter((r) => r.family === name);
  const evaluated = data.exits.some((r) => r.figures.positions > 0);
  return (
    <>
      {data.warnings.length ? (
        <ul className="sr-notices">
          {data.warnings.map((key) => {
            const [title, text] = EXIT_WARNINGS[key] ?? [code(key), ""];
            return (
              <li key={key}>
                <strong>{title}</strong> {text}
              </li>
            );
          })}
        </ul>
      ) : null}
      {evaluated ? null : (
        <div className="sr-empty">
          Kein Fall ist für diese Einstellungen vollständig belegt. Unten steht,
          woran es liegt.
        </div>
      )}
      <Bars
        rows={data.exits}
        metric={metric}
        nav={nav}
        picked={picked}
        colors={colors}
        onToggle={toggle}
      />
      {evaluated ? (
        <>
          <Curves
            curves={data.curves}
            names={Object.fromEntries(
              picked.map((c) => [c, byCode.get(c)?.name ?? c]),
            )}
            colors={colors}
            sample={q.sample}
          />
          <div className="sr-duo">
            <ExitColumns
              title="Ergebnis nach Haltedauer"
              rows={family("TIME")}
              note="Fester Verkauf nach dieser Zeit."
            />
            <ExitColumns
              title="Ergebnis nach Gewinn- und Verlustgrenze"
              rows={[...family("PROFIT"), ...family("LOSS")]}
              note="Verkauf an der ersten erreichten Grenze, sonst nach 300 s."
            />
          </div>
          <Cases q={q} nav={nav} picked={picked} names={byCode} data={data} />
        </>
      ) : null}
      <div className="sr-duo">
        <Reach data={data} />
        <Forward data={data} variant={q.variant} />
      </div>
      <p className="sr-fresh">
        Regeln {data.protocol}, festgelegt {when(data.cutoff_at)}. Spätere
        Änderungen bekommen eine neue Version und eine eigene Prüfung.
      </p>
    </>
  );
}

const WIDTH: Record<ExitMetric, "signed" | "plain"> = {
  net: "signed",
  mean: "signed",
  fees: "plain",
  drawdown: "plain",
  coverage: "plain",
};

export function show(value: number | null, metric: ExitMetric): string {
  if (metric === "net") return signed(value);
  if (metric === "mean") return signed(value, 4);
  if (metric === "drawdown") return sol(value);
  return share(value);
}

function Bars({
  rows,
  metric,
  nav,
  picked,
  colors,
  onToggle,
}: {
  rows: ExitRow[];
  metric: ExitMetric;
  nav: Navigation;
  picked: string[];
  colors: Record<string, string>;
  onToggle: (row: ExitRow) => void;
}) {
  const values = rows.map((row) => exitValue(row, metric));
  const most = Math.max(...values.map((v) => Math.abs(v ?? 0)), 0) || 1;
  const both = WIDTH[metric] === "signed";
  return (
    <section className="sr-box" aria-labelledby="sr-exits-title">
      <header>
        <h2 id="sr-exits-title">Exits im Vergleich</h2>
        <Segments
          label="Kennzahl"
          options={EXIT_METRICS}
          value={metric}
          onChange={(next) => nav.set({ wert: next === "net" ? "" : next })}
        />
      </header>
      <div className="sr-scroll" tabIndex={0} aria-label="Exits im Vergleich">
        <table className="sr-exits">
          <caption className="ck-sr">
            Ergebnis je Exit-Regel an den gewählten Fällen
          </caption>
          <thead>
            <tr>
              <th scope="col">Exit</th>
              <th scope="col">
                {EXIT_METRICS.find(([key]) => key === metric)?.[1]}
              </th>
              <th scope="col">Fälle</th>
              <th scope="col">Treffer</th>
              <th scope="col">Profitfaktor</th>
              <th scope="col">Verlust vermieden¹</th>
              <th scope="col">Gewinn entgangen¹</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row, index) => {
              const value = values[index];
              const on = picked.includes(row.code);
              const size = (Math.abs(value ?? 0) / most) * (both ? 50 : 100);
              const against = row.reference ? null : row.against_reference;
              return (
                <tr key={row.code} title={row.rule}>
                  <th scope="row">
                    <label className="sr-pick">
                      <input
                        type="checkbox"
                        checked={on}
                        onChange={() => onToggle(row)}
                        aria-label={`${row.name} in der Kurve zeigen`}
                        style={on ? { accentColor: colors[row.code] } : {}}
                      />
                      <span>
                        {row.name}
                        <small>
                          {EXIT_FAMILIES[row.family] ?? row.family}
                          {row.reference ? " · Referenz" : ""}
                          {row.primary ? " · Hauptfrage" : ""}
                          {row.longer ? " · längere Beobachtung nötig" : ""}
                        </small>
                      </span>
                    </label>
                  </th>
                  <td>
                    <span className="sr-bar" data-both={both ? "" : undefined}>
                      <i
                        aria-hidden="true"
                        data-tone={both ? tone(value) : "plain"}
                        style={{
                          width: `${size}%`,
                          left: both
                            ? `${(value ?? 0) < 0 ? 50 - size : 50}%`
                            : 0,
                        }}
                      />
                    </span>
                    <b data-tone={both ? tone(value) : undefined}>
                      {show(value, metric)}
                    </b>
                  </td>
                  <td>{num(row.figures.positions)}</td>
                  <td>{share(row.figures.hit_rate, 0)}</td>
                  <td>{ratio(row.figures.profit_factor)}</td>
                  <td>{against ? sol(against.losses_avoided) : "–"}</td>
                  <td>{against ? sol(against.gains_missed) : "–"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <footer>
        <small>
          Werte in SOL oder Prozent, nach allen Kosten. Bis zu vier Exits für
          Kurve und Einzelfälle ankreuzen. ¹ Gegenüber dem Verkauf nach 60 s an
          denselben Fällen. Gebührenanteil: Gebühren je SOL Einsatz, ohne
          Slippage und Preiswirkung.
        </small>
      </footer>
    </section>
  );
}

// --- single cases, best and worst moment ---------------------------------------------------------

function Range({ low, high }: { low: number; high: number }) {
  // A fixed scale of ±50 %, so rows can be compared; beyond it the bar ends.
  const at = (value: number) => 50 + Math.max(-0.5, Math.min(0.5, value)) * 100;
  return (
    <span className="sr-range" aria-hidden="true">
      <i
        data-tone="down"
        style={{ left: `${at(low)}%`, width: `${50 - at(Math.min(low, 0))}%` }}
      />
      <i
        data-tone="up"
        style={{ left: "50%", width: `${at(Math.max(high, 0)) - 50}%` }}
      />
    </span>
  );
}

function Cases({
  q,
  nav,
  picked,
  names,
  data,
}: {
  q: ReturnType<typeof query>;
  nav: Navigation;
  picked: string[];
  names: Map<string, ExitRow>;
  data: Ready;
}) {
  const offset = Number(nav.extra("seite")) || 0;
  const found = useRead<ExitCases>(
    path("exits/cases", {
      ...q,
      pick: picked.join(","),
      offset: String(offset),
      limit: String(PAGE),
    }),
  );
  const e = data.excursion;
  return (
    <Box title="Bester und schlechtester Stand je Fall">
      <div className="sr-stats">
        <span className="sr-stat">
          <small>Bester Stand, Median (MFE)</small>
          <b data-tone={tone(e.mfe_median)}>{signedShare(e.mfe_median)}</b>
        </span>
        <span className="sr-stat">
          <small>Schlechtester Stand, Median (MAE)</small>
          <b data-tone={tone(e.mae_median)}>{signedShare(e.mae_median)}</b>
        </span>
        <span className="sr-stat">
          <small>Bester Stand nach</small>
          <b>{duration(e.mfe_at_median)}</b>
        </span>
      </div>
      <p className="sr-muted">
        Beides kennt man erst hinterher. Keine Regel ist daran angepasst.
      </p>
      <Kept polled={found} what="Einzelfälle">
        {(cases) => (
          <>
            <div className="sr-scroll" tabIndex={0} aria-label="Einzelfälle">
              <table>
                <caption className="ck-sr">
                  Einzelfälle mit dem Ergebnis der gewählten Exits
                </caption>
                <thead>
                  <tr>
                    <th scope="col">Signal</th>
                    <th scope="col">Token</th>
                    <th scope="col">Wallet</th>
                    <th scope="col">Schlechtester bis bester Stand</th>
                    {cases.picked.map((c) => (
                      <th key={c} scope="col">
                        {names.get(c)?.name ?? c}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {cases.cases.map((item) => (
                    <tr key={item.key}>
                      <th scope="row">
                        <button
                          type="button"
                          className="sr-link"
                          onClick={() => nav.open(`signal:${item.key}`)}
                        >
                          {when(item.signal_at)}
                        </button>
                      </th>
                      <td>
                        <TokenButton
                          mint={item.mint}
                          onOpen={(token) =>
                            nav.open(`signals:${q.variant}`, { token })
                          }
                        />
                      </td>
                      <td>
                        {item.wallet ? (
                          <WalletButton
                            address={item.wallet}
                            onOpen={(a) => nav.open(`wallet:${a}`)}
                          />
                        ) : (
                          "–"
                        )}
                      </td>
                      <td>
                        {item.mfe === null || item.mae === null ? (
                          "–"
                        ) : (
                          <>
                            <Range low={item.mae} high={item.mfe} />
                            {signedShare(item.mae)} / {signedShare(item.mfe)}
                          </>
                        )}
                      </td>
                      {cases.picked.map((c) => {
                        const exit = item.exits[c];
                        return (
                          <td key={c}>
                            {exit?.net === null || exit === undefined ? (
                              <small>{code(exit?.reason)}</small>
                            ) : (
                              <>
                                <Money value={exit.net} digits={4} />{" "}
                                <small>{duration(exit.held)}</small>
                              </>
                            )}
                          </td>
                        );
                      })}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <Pager
              offset={cases.offset}
              limit={cases.limit}
              total={cases.total}
              onChange={(next) => nav.set({ seite: next ? String(next) : "" })}
            />
          </>
        )}
      </Kept>
    </Box>
  );
}

// --- why cases are missing, and the forward test ------------------------------------------------------

const STAGES: Record<string, string> = {
  ENTRY_UNAVAILABLE: "Einstieg nicht belegt",
  ENTRY_OBSERVABLE: "Einstieg belegt",
  EXIT_UNAVAILABLE: "Einstieg belegt, Ausstieg nicht",
  EXIT_OBSERVABLE: "Ausstieg belegt, Verlauf unvollständig",
  MARKET_MIGRATED: "Zu PumpSwap gewechselt",
  MARKET_INACTIVE: "Belegt ohne Handel",
  DATA_GAP: "Datenlücke",
  RESEARCH_COMPLETE: "Verlauf über 10 Minuten belegt",
};

function Reach({ data }: { data: Ready }) {
  const { signals, stages, gaps, gap_names } = data.reach;
  return (
    <Box title="Wie weit die Daten reichen">
      <p className="sr-muted">
        Alle {num(signals)} Signale dieser Strategie im Zeitraum, bei{" "}
        {data.reach.delay} s Verzögerung.
      </p>
      {Object.entries(stages).map(([key, count]) => (
        <div key={key}>
          <Metric label={STAGES[key] ?? code(key)} value={num(count)} />
          <Track part={count} whole={signals} color="#7d92b5" />
        </div>
      ))}
      <h3>Warum der Verlauf abbricht</h3>
      {Object.entries(gaps).map(([key, count]) => (
        <Metric
          key={key}
          label={gap_names[key] ?? code(key)}
          value={num(count)}
        />
      ))}
    </Box>
  );
}

function Forward({ data, variant }: { data: Ready; variant: string }) {
  const mine = data.validation.hypotheses.find((h) => h.variant === variant);
  const row = data.exits.find((r) => r.code === mine?.exit);
  return (
    <Box title="Unabhängige Prüfung">
      {mine ? (
        <p>
          <b>Vorab festgelegt:</b> „{mine.exit_name}“ gegen Verkauf nach 60 s.
          Begründung: {mine.why}.
        </p>
      ) : (
        <p>Für diese Vergleichsgruppe wurde keine Hauptfrage festgelegt.</p>
      )}
      {row ? (
        <>
          <Metric
            label="Bisher auf neuen Daten"
            hint="nur Signale nach dem Festlegen der Regeln"
            value={
              row.forward.positions
                ? `${num(row.forward.positions)} Fälle, ${signed(row.forward.net)} SOL`
                : "noch kein Fall"
            }
          />
          <Metric
            label="Unterschied je Position, 90-%-Intervall"
            value={intervalText(row.against_reference?.difference ?? undefined)}
          />
        </>
      ) : null}
      {data.validation.horizons.map((h) => (
        <Metric
          key={h.hours}
          label={h.hours >= 48 ? `${h.hours / 24} Tage` : `${h.hours} Stunden`}
          hint={
            h.evaluated_at
              ? `ausgewertet ${when(h.evaluated_at)}`
              : `fällig ${when(h.due_at)}`
          }
          value={
            h.state === "EVALUATED"
              ? code(h.verdicts[variant] ?? "INSUFFICIENT_EVIDENCE")
              : code(h.state)
          }
        />
      ))}
      <p className="sr-muted">
        Ablauf der Zeit allein bestätigt nichts: Ohne genug unabhängige Fälle
        lautet das Ergebnis „zu wenig Daten“.
      </p>
    </Box>
  );
}
