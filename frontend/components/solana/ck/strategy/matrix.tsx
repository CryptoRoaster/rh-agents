"use client";
import type { ReactNode } from "react";
import {
  code,
  ratio,
  SERIES,
  share,
  signedShare,
  sol,
  type StrategyId,
  type StrategyView,
} from "@/lib/strategy";
import { Dot, intervalText, Money, Segments } from "./parts";

export type MatrixView = "result" | "costs" | "exclusions" | "validation";
const VIEWS = [
  ["result", "Ergebnis"],
  ["costs", "Kosten"],
  ["exclusions", "Ausschlüsse"],
  ["validation", "Validierung"],
] as const;

type Column = [string, (s: StrategyView) => ReactNode];
const reason =
  (...keys: string[]) =>
  (s: StrategyView) =>
    keys.reduce((sum, key) => sum + (s.funnel[key] ?? 0), 0);

const COLUMNS: Record<MatrixView, Column[]> = {
  result: [
    ["Positionen", (s) => s.figures.positions],
    ["Netto SOL", (s) => <Money value={s.figures.net} />],
    ["Ø SOL", (s) => <Money value={s.figures.mean} digits={4} />],
    ["ROI¹", (s) => signedShare(s.figures.roi)],
    ["Treffer", (s) => share(s.figures.hit_rate)],
    ["Profitfaktor", (s) => ratio(s.figures.profit_factor)],
    ["Max. DD²", (s) => sol(s.figures.max_drawdown)],
    ["Ohne Top-1", (s) => <Money value={s.figures.without_top1} />],
  ],
  costs: [
    ["Brutto SOL", (s) => <Money value={s.figures.gross} />],
    ["Handelsgebühren", (s) => sol(s.figures.trading, 4)],
    ["Netzwerk", (s) => sol(s.figures.network, 4)],
    ["Priorität", (s) => sol(s.figures.priority, 4)],
    ["Slippage", (s) => sol(s.figures.slippage, 4)],
    ["Preiswirkung", (s) => sol(s.figures.impact, 4)],
    ["Netto SOL", (s) => <Money value={s.figures.net} />],
    ["Kapital gebunden³", (s) => sol(s.figures.peak_capital, 2)],
  ],
  exclusions: [
    ["Signale", (s) => s.signals],
    ["Sicherheit nicht bestanden", reason("SECURITY_FAILED")],
    ["Sicherheit unbekannt", reason("SECURITY_UNKNOWN")],
    ["Einstiegskurs fehlt", reason("ENTRY_UNKNOWN", "LATE_INFORMATION")],
    ["Ausstiegskurs fehlt", reason("EXIT_UNKNOWN")],
    ["Liquidität", reason("LIQUIDITY")],
    ["Markt nicht unterstützt", reason("UNSUPPORTED_MARKET")],
    ["Position schon offen⁴", reason("OVERLAPPING", "CAPITAL_LIMIT")],
    ["Andere Stichprobe", reason("OTHER_SAMPLE")],
    ["Gewertet", reason("COUNTED")],
  ],
  validation: [
    ["Entwicklung", (s) => s.samples?.dev.positions ?? "–"],
    ["Unabhängig", (s) => s.samples?.forward.positions ?? "–"],
    ["Handelstage", (s) => s.figures.days ?? 0],
    ["Token", (s) => s.figures.tokens ?? 0],
    ["90-%-Intervall Ø SOL", (s) => intervalText(s.figures.interval)],
    ["Vorsprung vor Momentum", (s) => intervalText(s.against_momentum)],
    ["Robustheit", (s) => code(s.figures.robustness ?? "NOT_ASSESSABLE")],
    ["Prüfung", (s) => code(s.validation_verdict ?? "PENDING")],
  ],
};

const NOTES: Record<MatrixView, string> = {
  result:
    "¹ Netto geteilt durch die Summe der Einsätze. ² Größter Rückgang nach einzelnen Positionen. Kein Einstieg ergibt 0 SOL.",
  costs:
    "³ Höchstes gleichzeitig gebundenes Kapital. Brutto minus alle Kosten ergibt genau Netto. Slippage, fehlgeschlagene Versuche und Prioritätsgebühr sind Annahmen.",
  exclusions:
    "Je Signal zählt genau ein Grund, die Summe ergibt alle Signale. ⁴ Im selben Markt lief schon eine Position oder die Kapitalgrenze war erreicht.",
  validation:
    "Unabhängig sind nur Signale nach dem Einfrieren der Regeln. Intervalle sind über Token gebündelt.",
};

export function Matrix({
  strategies,
  view,
  onView,
  onOpen,
}: {
  strategies: StrategyView[];
  view: MatrixView;
  onView: (view: MatrixView) => void;
  onOpen: (id: StrategyId) => void;
}) {
  const columns = COLUMNS[view];
  return (
    <section className="sr-box sr-matrix" aria-labelledby="sr-matrix-title">
      <header>
        <h2 id="sr-matrix-title">Vergleichsmatrix</h2>
        <Segments
          label="Ansicht der Matrix"
          options={VIEWS}
          value={view}
          onChange={onView}
        />
      </header>
      <div className="sr-scroll" tabIndex={0} aria-label="Vergleichsmatrix">
        <table>
          <caption className="ck-sr">
            Strategien und Vergleichsgruppen, jede für sich
          </caption>
          <thead>
            <tr>
              <th scope="col">Strategie</th>
              {columns.map(([name]) => (
                <th key={name} scope="col">
                  {name}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {strategies.map((s) => (
              <tr key={s.id} onClick={() => onOpen(s.id)}>
                <th scope="row">
                  <button
                    type="button"
                    onClick={(event) => {
                      event.stopPropagation();
                      onOpen(s.id);
                    }}
                  >
                    <Dot id={s.id} /> {SERIES[s.id].name}
                    {["M", "R", "F"].includes(s.id) ? " (Basis)" : ""}
                  </button>
                </th>
                {columns.map(([name, cell]) => (
                  <td key={name}>{cell(s)}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <footer>
        <small>{NOTES[view]}</small>
      </footer>
    </section>
  );
}
