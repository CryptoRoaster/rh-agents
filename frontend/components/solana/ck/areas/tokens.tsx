"use client";
import { useEffect, useMemo, useState } from "react";
import {
  change,
  clock,
  reasonLabel,
  label,
  num,
  short,
  tokenListPath,
  when,
  windowLabel,
  withRun,
  type QualityReport,
  plain,
} from "@/lib/cockpit";
import {
  OUTCOME_WINDOWS,
  formatSol,
  outcomesPath,
  type Launch,
  type LaunchDetail,
  type OutcomeRanking,
} from "@/lib/solana";
import { useCockpit, useRead } from "../shell";
import { LaunchDepthSection, RunDepthPanel } from "./depth";
import {
  Details,
  Empty,
  Facts,
  Figure,
  Figures,
  Panel,
  Read,
  SelectionNote,
  Table,
  Tag,
} from "../ui";

type Page = {
  now: string;
  total: number;
  items: (Launch & {
    run_label?: string | null;
    time_sources?: TimeSources;
  })[];
  selection: {
    scope: "RUN" | "ALL";
    label: string;
    run_id: string | null;
    mixed: boolean;
    note: string | null;
  };
};

interface TimeSources {
  creation: { at: string | null; basis: string | null; quality: string };
  created_no_later_than: string | null;
  observed_at: string;
}

const PHASES = ["BONDING_CURVE", "CURVE_COMPLETE", "MIGRATED"];
const MODES = ["STANDARD", "MAYHEM", "UNKNOWN"];
const PRICES = ["VERIFIED", "VIRTUAL_ADJUSTED", "UNVERIFIED", "UNKNOWN"];
const PAGE = 50;

function creationText(item: {
  time_sources?: TimeSources;
  discovered_at: string;
}) {
  const sources = item.time_sources;
  if (sources?.creation.at)
    return {
      text: when(sources.creation.at),
      short: clock(sources.creation.at),
      bound: null,
      evidence: "measured" as const,
    };
  const bound = sources?.created_no_later_than ?? item.discovered_at;
  return {
    text: `unbekannt, spätestens ${when(bound)}`,
    short: "unbekannt",
    bound: `spätestens ${clock(bound)}`,
    evidence: "missing" as const,
  };
}

function priceEvidence(quality: string | undefined) {
  if (quality === "VERIFIED") return "measured" as const;
  if (quality === "VIRTUAL_ADJUSTED") return "derived" as const;
  return "missing" as const;
}

function Select({
  name,
  value,
  options,
  onChange,
}: {
  name: string;
  value: string | null;
  options: string[];
  onChange: (value: string | null) => void;
}) {
  return (
    <label>
      {name}
      <select
        value={value ?? ""}
        onChange={(event) => onChange(event.target.value || null)}
      >
        <option value="">Alle</option>
        {options.map((option) => (
          <option key={option} value={option}>
            {label(option)}
          </option>
        ))}
      </select>
    </label>
  );
}

// Token Discovery: the run's launches with filters, sorting and a detail view.
export function TokenArea() {
  const { run } = useCockpit();
  const [sort, setSort] = useState<"age" | "score">("age");
  const [phase, setPhase] = useState<string | null>(null);
  const [mode, setMode] = useState<string | null>(null);
  const [priceQuality, setPriceQuality] = useState<string | null>(null);
  const [search, setSearch] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  useEffect(() => {
    const id = setTimeout(() => setQuery(search), 300);
    return () => clearTimeout(id);
  }, [search]);
  const path = useMemo(
    () =>
      tokenListPath({
        run,
        sort,
        phase,
        mode,
        priceQuality,
        search: query,
        offset,
      }),
    [run, sort, phase, mode, priceQuality, query, offset],
  );
  const page = useRead<Page>(path);
  const quality = useRead<QualityReport>(withRun("quality", run));
  const reset =
    <T,>(setter: (value: T) => void) =>
    (value: T) => {
      setOffset(0);
      setter(value);
    };
  return (
    <>
      <Read polled={quality} what="Datenqualität des Laufs">
        {(report) => (
          <>
            <SelectionNote selection={report.selection} />
            <RunFigures report={report} />
          </>
        )}
      </Read>
      <div className="ck-split">
        <Panel
          title="Launches"
          id="launches"
          aside={
            page.state === "ready" ? (
              <span className="ck-note">{num(page.data.total)} Treffer</span>
            ) : null
          }
        >
          <form
            className="ck-toolbar"
            role="search"
            aria-label="Launches filtern"
            onSubmit={(event) => event.preventDefault()}
          >
            <label>
              Suche (Symbol, Name, Mint)
              <input
                type="search"
                value={search}
                maxLength={64}
                onChange={(event) => {
                  setOffset(0);
                  setSearch(event.target.value);
                }}
              />
            </label>
            <label>
              Sortierung
              <select
                value={sort}
                onChange={(event) =>
                  reset(setSort)(event.target.value as "age" | "score")
                }
              >
                <option value="age">Neueste zuerst</option>
                <option value="score">Höchster Score zuerst</option>
              </select>
            </label>
            <Select
              name="Phase"
              value={phase}
              options={PHASES}
              onChange={reset(setPhase)}
            />
            <Select
              name="Launch-Modus"
              value={mode}
              options={MODES}
              onChange={reset(setMode)}
            />
            <Select
              name="Preisqualität"
              value={priceQuality}
              options={PRICES}
              onChange={reset(setPriceQuality)}
            />
          </form>
          <Read polled={page} what="Launches">
            {(data) =>
              data.items.length === 0 ? (
                <Empty>
                  Kein Launch passt zu diesen Filtern. Filter zurücksetzen oder
                  einen anderen Lauf wählen.
                </Empty>
              ) : (
                <>
                  <Table
                    caption="Launches des gewählten Laufs"
                    head={[
                      { text: "Token" },
                      { text: "Phase und Modus" },
                      { text: "Preisqualität" },
                      { text: "Erstellt" },
                      { text: "Finality" },
                    ]}
                  >
                    {data.items.map((item) => {
                      const created = creationText(item);
                      return (
                        <tr key={item.id} aria-selected={selected === item.id}>
                          <td>
                            <button
                              type="button"
                              className="ck-row-button"
                              onClick={() => setSelected(item.id)}
                              aria-label={`Details zu ${plain(item.symbol ?? item.mint, 32)}`}
                            >
                              {plain(item.symbol, 24)}
                            </button>
                            <div className="ck-note ck-mono">
                              {short(item.mint)}
                              {data.selection.scope === "ALL" && item.run_label
                                ? ` · ${item.run_label}`
                                : ""}
                            </div>
                          </td>
                          <td>
                            <div>{label(item.phase)}</div>
                            <Tag
                              evidence={
                                item.launch_mode === "UNKNOWN" ||
                                !item.launch_mode
                                  ? "missing"
                                  : "measured"
                              }
                            >
                              {label(item.launch_mode)}
                            </Tag>
                          </td>
                          <td>
                            <Tag evidence={priceEvidence(item.price_quality)}>
                              {label(item.price_quality)}
                            </Tag>
                          </td>
                          <td>
                            <Tag evidence={created.evidence}>
                              {created.short}
                            </Tag>
                            {created.bound ? (
                              <div className="ck-note">{created.bound}</div>
                            ) : null}
                          </td>
                          <td>{label(item.finality)}</td>
                        </tr>
                      );
                    })}
                  </Table>
                  <div className="ck-toolbar">
                    <button
                      type="button"
                      className="ck-button"
                      disabled={offset === 0}
                      onClick={() => setOffset(Math.max(0, offset - PAGE))}
                    >
                      Zurück
                    </button>
                    <span className="ck-note">
                      {num(offset + 1)}–
                      {num(Math.min(offset + PAGE, data.total))} von{" "}
                      {num(data.total)}
                    </span>
                    <button
                      type="button"
                      className="ck-button"
                      disabled={offset + PAGE >= data.total}
                      onClick={() => setOffset(offset + PAGE)}
                    >
                      Weiter
                    </button>
                  </div>
                </>
              )
            }
          </Read>
        </Panel>
        <Panel title="Token-Detail" id="detail">
          {selected === null ? (
            <Empty>
              Einen Launch in der Liste wählen, um Preis, Liquidität,
              Zeitquellen und Messfenster zu sehen.
            </Empty>
          ) : (
            <TokenDetail id={selected} />
          )}
        </Panel>
      </div>
      <Outcomes run={run} onSelect={setSelected} />
      <RunDepthPanel />
    </>
  );
}

function reasonText(reasons: string[]) {
  return (
    reasons.map((reason) => reasonLabel(reason)).join(", ") || "ohne Grund"
  );
}

// Outcomes of the run: the comparable ranking apart from every raw
// observation, each excluded one with its reason. Observed curve prices only.
function Outcomes({
  run,
  onSelect,
}: {
  run: string | null;
  onSelect: (id: string) => void;
}) {
  const [seconds, setSeconds] = useState<number>(OUTCOME_WINDOWS[0]);
  const outcomes = useRead<OutcomeRanking>(withRun(outcomesPath(seconds), run));
  return (
    <Panel
      title="Outcomes"
      id="outcomes"
      aside={
        <label className="ck-field">
          Messfenster
          <select
            value={seconds}
            onChange={(event) => setSeconds(Number(event.target.value))}
          >
            {OUTCOME_WINDOWS.map((value) => (
              <option key={value} value={value}>
                {windowLabel(value)}
              </option>
            ))}
          </select>
        </label>
      }
    >
      <p className="ck-note">
        Beobachtete Kursänderung auf der Bonding Curve, kein realisierbares
        Handelsergebnis. Gerankt werden nur vergleichbare Fenster:
        Standard-Launches mit ausreichender Preisevidenz.
      </p>
      <Read polled={outcomes} what="Outcomes">
        {(data) => {
          const stats = data.statistics;
          return (
            <>
              {stats ? (
                <Figures>
                  <Figure
                    value={num(stats.windows)}
                    label="Fenster geplant"
                    evidence="context"
                  />
                  <Figure
                    value={num(stats.comparable)}
                    label="Gemessen, vergleichbar"
                    evidence="measured"
                  />
                  <Figure
                    value={num(stats.excluded)}
                    label="Gemessen, nicht vergleichbar"
                    evidence="excluded"
                  />
                  <Figure
                    value={num(stats.windows - stats.measured)}
                    label="Nicht gemessen"
                    evidence="pending"
                    hint="fällig nach Laufende, Kurve beendet oder ohne Referenz"
                  />
                </Figures>
              ) : (
                <Empty>
                  Für dieses Fenster gibt es in der Auswahl keine geplanten
                  Messungen.
                </Empty>
              )}
              <div className="ck-cols">
                <div>
                  <h3>
                    Ranking, nur vergleichbar (beste{" "}
                    {num(Math.min(15, data.ranking.length))})
                  </h3>
                  {data.ranking.length === 0 ? (
                    <Empty>Kein vergleichbares Fenster gemessen.</Empty>
                  ) : (
                    <Table
                      caption="Vergleichbare Outcomes, nach Kursänderung"
                      head={[
                        { text: "Token" },
                        { text: "Kursänderung", numeric: true },
                      ]}
                    >
                      {data.ranking.slice(0, 15).map((item) => (
                        <tr key={item.launch_id}>
                          <td>
                            <button
                              type="button"
                              className="ck-row-button"
                              onClick={() => onSelect(item.launch_id)}
                            >
                              {plain(item.symbol ?? item.mint, 24)}
                            </button>
                          </td>
                          <td className="ck-num">
                            {change(item.price_change)}
                          </td>
                        </tr>
                      ))}
                    </Table>
                  )}
                </div>
                <div>
                  <h3>
                    Alle Messungen ({num(data.raw_total)}, erste{" "}
                    {num(Math.min(15, data.raw_observations.length))})
                  </h3>
                  {data.raw_observations.length === 0 ? (
                    <Empty>Keine gemessenen Fenster.</Empty>
                  ) : (
                    <Table
                      caption="Alle gemessenen Fenster mit Vergleichbarkeit"
                      head={[
                        { text: "Token" },
                        { text: "Modus" },
                        { text: "Vergleichbar" },
                        { text: "Kursänderung", numeric: true },
                      ]}
                    >
                      {data.raw_observations.slice(0, 15).map((item) => (
                        <tr key={item.launch_id}>
                          <td>{plain(item.symbol ?? item.mint, 24)}</td>
                          <td>{label(item.launch_mode)}</td>
                          <td>
                            {item.comparable ? (
                              <Tag evidence="measured">ja</Tag>
                            ) : (
                              <span>
                                <Tag evidence="excluded">nein</Tag>{" "}
                                <span className="ck-note">
                                  {reasonText(item.exclusion_reasons)}
                                </span>
                              </span>
                            )}
                          </td>
                          <td className="ck-num">
                            {change(item.price_change)}
                          </td>
                        </tr>
                      ))}
                    </Table>
                  )}
                </div>
              </div>
            </>
          );
        }}
      </Read>
    </Panel>
  );
}

function RunFigures({ report }: { report: QualityReport }) {
  const runs = report.runs;
  const launches = runs.reduce((sum, item) => sum + item.launches, 0);
  const stored = runs.every((item) => item.dq_records === "STORED");
  const pick = (name: "by_mode" | "price_quality") => {
    const total: Record<string, number> = {};
    for (const item of runs) {
      const source =
        item.dq_records === "STORED"
          ? item.stored[name]
          : (item.derived.launches[name] ?? {});
      for (const [key, value] of Object.entries(source))
        total[key] = (total[key] ?? 0) + value;
    }
    return total;
  };
  const modes = pick("by_mode");
  const prices = pick("price_quality");
  const evidence = stored ? "measured" : "derived";
  return (
    <Panel title="Launches im Überblick" id="token-figures">
      <Figures>
        <Figure value={num(launches)} label="Launches" evidence="measured" />
        <Figure
          value={num(modes.STANDARD ?? 0)}
          label="Standard-Modus"
          evidence={evidence}
        />
        <Figure
          value={num(modes.MAYHEM ?? 0)}
          label="Mayhem-Modus"
          evidence={evidence}
          hint="Programmmodus, kein Betrugshinweis"
        />
        <Figure
          value={num(prices.VERIFIED ?? 0)}
          label="Preis verifiziert"
          evidence={evidence}
        />
        <Figure
          value={num(prices.VIRTUAL_ADJUSTED ?? 0)}
          label="Preis virtuell bereinigt"
          evidence="derived"
        />
      </Figures>
      {!stored ? (
        <p className="ck-note">
          Mindestens ein gewählter Lauf hat keine gespeicherten DQ-Einträge;
          Modus und Preisqualität sind dort beim Lesen abgeleitet.
        </p>
      ) : null}
    </Panel>
  );
}

function TokenDetail({ id }: { id: string }) {
  const detail = useRead<LaunchDetail & { time_sources?: TimeSources }>(
    `launches/${id}`,
  );
  return (
    <Read polled={detail} what="Token-Detail">
      {(item) => {
        const created = creationText(item);
        return (
          <>
            <h3>
              {plain(item.symbol, 24)}{" "}
              <span className="ck-note">{plain(item.name, 48)}</span>
            </h3>
            <Facts
              items={[
                [
                  "Mint",
                  <span key="m" className="ck-mono">
                    {item.mint ?? "unbekannt"}
                  </span>,
                ],
                [
                  "Bonding Curve",
                  <span key="c" className="ck-mono">
                    {item.curve_account}
                  </span>,
                ],
                ["Phase", label(item.phase)],
                ["Launch-Modus", label(item.launch_mode)],
                [
                  "Erstellt",
                  <Tag key="t" evidence={created.evidence}>
                    {created.text}
                  </Tag>,
                ],
                ["Erstmals beobachtet", when(item.discovered_at)],
                [
                  "Preis",
                  item.price ? (
                    <span key="p">
                      {formatSol(item.price.sol_per_token).replace(
                        "UNKNOWN",
                        "unbekannt",
                      )}{" "}
                      je Token{" "}
                      <Tag evidence={priceEvidence(item.price_quality)}>
                        {label(item.price_quality)}
                      </Tag>
                    </span>
                  ) : (
                    "unbekannt"
                  ),
                ],
                [
                  "Liquidität (echte Reserven)",
                  item.liquidity
                    ? formatSol(item.liquidity.sol).replace(
                        "UNKNOWN",
                        "unbekannt",
                      )
                    : "unbekannt",
                ],
                ["Finality", label(item.finality)],
                [
                  "On-Chain bestätigt",
                  item.verified_on_chain ? "ja" : "nein oder unbekannt",
                ],
              ]}
            />
            <h3>Messfenster</h3>
            {item.outcomes.length === 0 ? (
              <Empty>Für diesen Launch sind keine Messfenster geplant.</Empty>
            ) : (
              <Table
                caption="Outcome-Messfenster des Launches"
                head={[
                  { text: "Fenster" },
                  { text: "Status" },
                  { text: "Vergleichbar" },
                  { text: "Kursänderung", numeric: true },
                ]}
              >
                {item.outcomes.map((window) => (
                  <tr key={window.window_seconds}>
                    <td>{windowLabel(window.window_seconds)}</td>
                    <td>
                      <Tag
                        evidence={
                          window.status === "MEASURED"
                            ? "measured"
                            : window.derived
                              ? "derived"
                              : window.status === "PENDING"
                                ? "pending"
                                : "context"
                        }
                      >
                        {label(window.status)}
                        {window.derived ? " (abgeleitet)" : ""}
                      </Tag>
                    </td>
                    <td>
                      {window.quality
                        ? window.quality.comparable
                          ? "ja"
                          : `nein: ${reasonText(window.quality.exclusion_reasons)}`
                        : "kein DQ-Eintrag"}
                    </td>
                    <td className="ck-num">
                      {change(window.measurement?.price_change)}
                    </td>
                  </tr>
                ))}
              </Table>
            )}
            <p className="ck-note">
              Beobachtete Kurvenpreise, kein realisierbares Handelsergebnis.
            </p>
            <LaunchDepthSection id={id} />
            <Details summary="Technische Details: Score, Flags, Evidenz">
              <Facts
                items={[
                  ["Score-Qualität", label(item.evidence_quality)],
                  [
                    "Bekannte Dimensionen",
                    item.dimension_completeness
                      ? `${item.dimension_completeness.known_count} von ${item.dimension_completeness.of}`
                      : "unbekannt",
                  ],
                  ["Flags", item.flags.join(", ") || "keine"],
                  [
                    "Unbekannte Felder",
                    item.unknown_fields.join(", ") || "keine",
                  ],
                  [
                    "Erste Signatur",
                    <span key="s" className="ck-mono">
                      {String(item.evidence.first_signature ?? "unbekannt")}
                    </span>,
                  ],
                  ["Sicherheit", "nicht bewertet; kein Handelspfad"],
                ]}
              />
            </Details>
          </>
        );
      }}
    </Read>
  );
}
