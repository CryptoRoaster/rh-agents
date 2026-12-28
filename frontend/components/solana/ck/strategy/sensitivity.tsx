"use client";
import { useState } from "react";
import { num, when } from "@/lib/cockpit";
import {
  code,
  FILTER_TEXT,
  FILTERS,
  researchPath,
  SERIES,
  share,
  signed,
  sol,
  type FollowerAudit,
  type Sensitivity,
  type SensitivityCell,
  type Validation,
} from "@/lib/strategy";
import { useRead } from "../shell";
import type { Navigation } from "./area";
import { Box, Dot, Kept, Money, Segments } from "./parts";

type Mode = "all" | "same";

// The colour carries the mean per position, not the sum: fewer executed
// positions must not look better. Two hues around a neutral middle, and the
// figure itself is always printed.
export function shade(cell: SensitivityCell, mode: Mode): string | undefined {
  const source = mode === "same" ? cell.same : cell;
  if (!source.positions || source.mean === null) return undefined;
  const strength = Math.min(1, Math.abs(source.mean) / cell.size / 0.15);
  const percent = Math.round(8 + strength * 34);
  return `color-mix(in srgb, ${source.mean < 0 ? "#c23d55" : "#058068"} ${percent}%, white)`;
}

export function SensitivityView({ nav }: { nav: Navigation }) {
  const [mode, setMode] = useState<Mode>("all");
  // The answer covers every delay and size: only the other filters load it anew.
  const found = useRead<Sensitivity>(
    researchPath("sensitivity", { ...nav.filters, delay: "30", size: "0.1" }),
  );
  return (
    <>
      <div className="sr-tools">
        <Segments
          label="Fälle"
          value={mode}
          options={
            [
              ["all", "Alle bewertbaren"],
              ["same", "Identische Fälle"],
            ] as const
          }
          onChange={setMode}
        />
        <Segments
          label="Kosten"
          value={nav.filters.cost}
          options={FILTERS.cost.map(
            (key) =>
              [
                key,
                key === "none"
                  ? "Ohne Kosten"
                  : FILTER_TEXT.cost[key].replace(" (Standard)", ""),
              ] as const,
          )}
          onChange={(cost) => nav.set({ cost })}
        />
      </div>
      <Kept polled={found} what="Sensitivität">
        {(data) => (
          <>
            {data.strategies.map((s) => (
              <section className="sr-box" key={s.id}>
                <header>
                  <h2>
                    <Dot id={s.id} /> {SERIES[s.id].name}
                  </h2>
                </header>
                <div
                  className="sr-scroll"
                  tabIndex={0}
                  aria-label={`${SERIES[s.id].name}: Zeitversatz und Einsatz`}
                >
                  <table className="sr-heat">
                    <caption className="ck-sr">
                      Netto in SOL je Zeitversatz und Einsatz
                    </caption>
                    <thead>
                      <tr>
                        <th scope="col">Einsatz</th>
                        {data.delays.map((d) => (
                          <th scope="col" key={d}>
                            {d} s
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {data.sizes.map((size) => (
                        <tr key={size}>
                          <th scope="row">{sol(size, 2)}</th>
                          {data.delays.map((delay) => {
                            const cell = s.cells.find(
                              (c) => c.delay === delay && c.size === size,
                            );
                            if (!cell) return <td key={delay}>–</td>;
                            const shown = mode === "same" ? cell.same : cell;
                            const chosen =
                              Number(nav.filters.delay) === delay &&
                              Math.round(Number(nav.filters.size) * 1e9) ===
                                size;
                            return (
                              <td key={delay}>
                                <button
                                  type="button"
                                  aria-pressed={chosen}
                                  style={{ background: shade(cell, mode) }}
                                  aria-label={`${delay} Sekunden, ${sol(size, 2)} SOL übernehmen: netto ${signed(shown.net)} SOL, ${shown.positions} Fälle`}
                                  onClick={() =>
                                    nav.set({
                                      delay: String(delay),
                                      size: String(size / 1e9),
                                      panel: "",
                                    })
                                  }
                                >
                                  <b>{signed(shown.net)}</b>
                                  <small>
                                    {num(shown.positions)} Fälle
                                    {mode === "all"
                                      ? ` · ${share(cell.coverage, 0)}`
                                      : ""}
                                  </small>
                                  {mode === "all" && cell.exit_unknown > 0 ? (
                                    <small>
                                      {num(cell.exit_unknown)} offen
                                    </small>
                                  ) : null}
                                </button>
                              </td>
                            );
                          })}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            ))}
            <div className="sr-note">
              Ein Feld übernimmt Zeitversatz und Einsatz für die ganze Seite.
              Die Farbe zeigt das Ergebnis je Position, nicht die Summe: Weniger
              Fälle wirken so nicht besser.{" "}
              {mode === "same"
                ? "„Identische Fälle“ zählt nur Signale, die bei jedem Zeitversatz bewertbar sind."
                : "Zwischen den Spalten wechseln die bewertbaren Fälle. „Identische Fälle“ gleicht sie an."}
            </div>
          </>
        )}
      </Kept>
      <FollowerSection />
    </>
  );
}

// --- why the older follower simulation looked better at 30 s ----------------------------------

function FollowerSection() {
  const found = useRead<Validation>("strategy-research/validation");
  if (found.state !== "ready" || !found.data.available) return null;
  const audit = found.data.follower_audit;
  return audit ? <FollowerBox audit={audit} /> : null;
}

export function FollowerBox({ audit }: { audit: FollowerAudit }) {
  const change = audit.compared.find((c) => c.to === 30);
  return (
    <Box title="Prüfung der bisherigen Folgesimulation">
      <p>
        Die Kurve in Wallet Intelligence summiert Positionen aller Wallets. Je
        Zeitversatz sind andere Positionen bepreist, deshalb ist die Summe kein
        Vergleich.
      </p>
      {change ? (
        <div className="sr-note">
          <b>Warum 30 s besser aussieht als 5 s:</b>{" "}
          {num(change.no_longer_priced)} verlustreiche Positionen (
          {signed(change.their_net_at_5)} SOL bei 5 s) fallen bei 30 s ohne
          belegten Kurs weg. Auf den {num(change.both)} gleichen Positionen
          beträgt die Änderung nur {signed(change.change_on_same)} SOL.
        </div>
      ) : null}
      <div
        className="sr-scroll"
        tabIndex={0}
        aria-label="Folgesimulation je Zeitversatz"
      >
        <table>
          <caption className="ck-sr">
            Folgesimulation: alle bepreisten und identische Positionen
          </caption>
          <thead>
            <tr>
              <th scope="col">Versatz</th>
              <th scope="col">Wallets</th>
              <th scope="col">Einstieg belegt</th>
              <th scope="col">Bepreist</th>
              <th scope="col">Netto SOL</th>
              <th scope="col">Treffer</th>
              <th scope="col">
                Identische ({num(audit.delays[0]?.same_positions.n)})
              </th>
            </tr>
          </thead>
          <tbody>
            {audit.delays.map((d) => (
              <tr key={d.delay}>
                <th scope="row">{d.delay} s</th>
                <td>{num(d.wallets_priced)}</td>
                <td>
                  {num(d.entries_proven)} von {num(d.positions)}
                </td>
                <td>{num(d.priced)}</td>
                <td>
                  <Money value={d.figures.net} />
                </td>
                <td>{share(d.figures.hit_rate)}</td>
                <td>
                  <Money value={d.same_positions.figures.net} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <details>
        <summary>Fehlende Daten bei 30 s</summary>
        <ul className="sr-list">
          {Object.entries(
            audit.delays.find((d) => d.delay === 30)?.missing ?? {},
          ).map(([key, count]) => (
            <li key={key}>
              {code(key)}: {num(count)}
            </li>
          ))}
        </ul>
      </details>
      <p className="sr-muted">
        Stand {when(audit.computed_at)} · Einsatz {sol(audit.size, 2)} SOL,
        Standardkosten · {audit.population}
      </p>
    </Box>
  );
}
