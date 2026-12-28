"use client";
import { useEffect, useRef, type ReactNode } from "react";
import { ArrowLeft, X } from "lucide-react";
import { duration, num } from "@/lib/cockpit";
import {
  code,
  FILTER_TEXT,
  ratio,
  researchPath,
  SERIES,
  share,
  signed,
  signedShare,
  sol,
  tone,
  type Filters,
  type PanelView,
  type StrategyDetail,
  type StrategyId,
  type Summary,
} from "@/lib/strategy";
import { useRead } from "../shell";
import type { Navigation } from "./area";
import { SystemStatus } from "../system-status";
import { CostsView } from "./costs";
import { ExitsView } from "./exits";
import { QualityView } from "./quality";
import { ConsensusView, SignalView, SignalsView } from "./signals";
import { MethodologyView, PatternsView, ValidationView } from "./research";
import { SensitivityView } from "./sensitivity";
import { WalletResearch, WalletsView } from "./wallets";
import {
  Box,
  Dot,
  figuresNote,
  intervalText,
  Kept,
  Metric,
  Money,
  Stat,
  TokenButton,
  Track,
  WalletButton,
} from "./parts";

// The side panel: details beside the comparison (desktop) or almost full screen
// (phone). It is a modal dialog: Escape, the backdrop and both buttons close it,
// and the page behind keeps its scroll position and its filters.

const TITLES: Record<PanelView["kind"], string> = {
  detail: "Strategie",
  signals: "Signalprotokoll",
  signal: "Signal im Detail",
  wallet: "Wallet in der Strategieforschung",
  sensitivity: "Zeitversatz und Einsatz",
  consensus: "Konsens-Ereignisse",
  patterns: "Marktmuster",
  wallets: "Nachahmung je Wallet",
  validation: "Validierung und Forschungsprotokoll",
  methodology: "Methodik",
  exits: "Exit-Vergleich",
  quality: "Datenqualität",
  costs: "Kosten und Budget",
  system: "Systemstatus",
};

const WIDE: PanelView["kind"][] = ["exits", "quality", "costs", "system"];
// These say themselves what they cover: the page's filters do not (all) apply.
const OWN_SETTINGS = WIDE;

export function settings(filters: Filters): string {
  return [
    FILTER_TEXT.period[filters.period],
    FILTER_TEXT.delay[filters.delay],
    FILTER_TEXT.size[filters.size],
    FILTER_TEXT.cost[filters.cost],
    FILTER_TEXT.security[filters.security],
    filters.sample === "common" ? "gemeinsame Fälle" : "alle Fälle",
  ].join(" · ");
}

export function ResearchPanel({
  panel,
  nav,
}: {
  panel: PanelView;
  nav: Navigation;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const identity = JSON.stringify(panel);
  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    // jsdom has no showModal; the attribute keeps the content reachable there.
    if (!element.open) {
      if (typeof element.showModal === "function") element.showModal();
      else element.setAttribute("open", "");
    }
  }, []);
  useEffect(() => {
    dialog.current?.scrollTo?.({ top: 0 });
  }, [identity]);
  const title =
    panel.kind === "detail" ? SERIES[panel.id].name : TITLES[panel.kind];
  return (
    <dialog
      ref={dialog}
      className="sr-drawer"
      data-wide={WIDE.includes(panel.kind) ? "" : undefined}
      aria-labelledby="sr-drawer-title"
      onCancel={(event) => {
        event.preventDefault();
        nav.close();
      }}
      onClick={(event) => {
        if (event.target === dialog.current) nav.close();
      }}
    >
      <div className="sr-drawer-body">
        <header>
          <button type="button" onClick={nav.close}>
            <ArrowLeft size={16} aria-hidden="true" /> Zum Vergleich
          </button>
          <span className="sr-badge">Hypothetisch</span>
          <button
            type="button"
            className="sr-icon"
            aria-label="Schließen"
            onClick={nav.close}
          >
            <X size={18} aria-hidden="true" />
          </button>
        </header>
        <h1 id="sr-drawer-title">{title}</h1>
        {OWN_SETTINGS.includes(panel.kind) ? null : (
          <p className="sr-muted">{settings(nav.filters)}</p>
        )}
        <Content panel={panel} nav={nav} />
      </div>
    </dialog>
  );
}

function Content({ panel, nav }: { panel: PanelView; nav: Navigation }) {
  switch (panel.kind) {
    case "detail":
      return <DetailView key={panel.id} id={panel.id} nav={nav} />;
    case "signals":
      return <SignalsView variant={panel.variant} nav={nav} />;
    case "signal":
      return <SignalView key={panel.key} id={panel.key} nav={nav} />;
    case "wallet":
      return (
        <WalletResearch
          key={panel.address}
          address={panel.address}
          filters={nav.filters}
          nav={nav}
        />
      );
    case "sensitivity":
      return <SensitivityView nav={nav} />;
    case "consensus":
      return <ConsensusView nav={nav} />;
    case "patterns":
      return <PatternsView nav={nav} />;
    case "wallets":
      return <WalletsView nav={nav} />;
    case "validation":
      return <ValidationView nav={nav} />;
    case "methodology":
      return <MethodologyView nav={nav} />;
    case "exits":
      return <ExitsView nav={nav} />;
    case "quality":
      return <QualityView nav={nav} />;
    case "costs":
      return <CostsView />;
    case "system":
      return (
        <section className="sr-box">
          <SystemStatus />
        </section>
      );
  }
}

// --- one strategy ------------------------------------------------------------------------------

const ABOUT: Record<StrategyId, string> = {
  A: "Der Kauf einer Wallet mit positiver Vorgeschichte löst das Signal aus. Entscheidend ist, was nach Erkennung, Sicherheitsprüfung und Kosten übrig bleibt.",
  B: "Mehrere vermutlich unabhängige Wallets kaufen denselben Token. Verbundene Wallets zählen als eine Stimme. Fehlende Hinweise belegen keine Unabhängigkeit.",
  C: "Ausgangspunkt ist ein Marktmerkmal. Welche Wallet handelt, spielt keine Rolle.",
  M: "Einfaches Momentum ist die Vergleichsbasis: Liefern Wallets und Muster mehr als ein steigender Kurs?",
  R: "Zufällig gezogene Zeitpunkte unter denselben Bedingungen.",
  F: "Einstieg, sobald die Sicherheit eines Marktes erstmals belegt ist.",
};

const GROUPS: Record<string, string> = {
  market_phase: "Marktphase",
  token_age: "Tokenalter",
  liquidity: "Liquidität",
  pattern: "Muster",
  wallet_hold: "Haltedauer der Wallet",
};

function SummaryTable({
  caption,
  rows,
  first,
}: {
  caption: string;
  first: string;
  rows: { key: string; name: ReactNode; item: Summary; note?: string }[];
}) {
  return (
    <div className="sr-scroll" tabIndex={0} aria-label={caption}>
      <table>
        <caption className="ck-sr">{caption}</caption>
        <thead>
          <tr>
            <th scope="col">{first}</th>
            <th scope="col">Signale</th>
            <th scope="col">Positionen</th>
            <th scope="col">Netto SOL</th>
            <th scope="col">Ø SOL</th>
            <th scope="col">Treffer</th>
            <th scope="col">Ausstieg fehlt</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(({ key, name, item, note }) => (
            <tr key={key}>
              <th scope="row">
                {name}
                {note ? <small>{note}</small> : null}
              </th>
              <td>{num(item.signals)}</td>
              <td>{num(item.figures.positions)}</td>
              <td>
                <Money value={item.figures.net} />
              </td>
              <td>
                <Money value={item.figures.mean} digits={4} />
              </td>
              <td>{share(item.figures.hit_rate)}</td>
              <td>{num(item.funnel.EXIT_UNKNOWN ?? 0)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function DetailView({ id, nav }: { id: StrategyId; nav: Navigation }) {
  const found = useRead<StrategyDetail>(
    researchPath(`strategy/${id}`, nav.filters),
  );
  return (
    <Kept polled={found} what={SERIES[id].name}>
      {(data) => {
        const f = data.figures;
        const open = data.funnel.EXIT_UNKNOWN ?? 0;
        const steps: [string, number][] = [
          ["Signale", data.signals],
          ["Sicherheit belegt oder zugelassen", data.permitted],
          ["Einstiegskurs belegt", data.entries_proven],
          ["Gewertet", f.positions],
        ];
        return (
          <>
            <section className="sr-box">
              <header>
                <h2>
                  <Dot id={id} /> {data.variant_name}
                </h2>
                <span className="sr-badge">
                  {data.validation_verdict === "SUPPORTED"
                    ? "Bestätigt"
                    : "Explorativ"}
                </span>
              </header>
              <p>{ABOUT[id]}</p>
              <p>
                <b>Regel:</b> {data.rule}. Ausstieg:{" "}
                {FILTER_TEXT.exit[data.exit] ?? data.exit}.
              </p>
              <div className="sr-stats">
                <Stat label="Netto SOL" value={<Money value={f.net} />} />
                <Stat label="ROI" value={signedShare(f.roi)} />
                <Stat label="Treffer" value={share(f.hit_rate)} />
                <Stat label="Positionen" value={num(f.positions)} />
              </div>
              <p className="sr-muted">
                {figuresNote(f)} · 90-%-Intervall je Position:{" "}
                {intervalText(f.interval)}
              </p>
            </section>
            <Box title="Vom Signal zum Ergebnis">
              {steps.map(([label, count]) => (
                <div key={label}>
                  <Metric label={label} value={num(count)} />
                  <Track
                    part={count}
                    whole={data.signals}
                    color={SERIES[id].color}
                  />
                </div>
              ))}
              <h3>Warum Signale nicht zählen</h3>
              {Object.entries(data.funnel)
                .filter(([key, count]) => key !== "COUNTED" && count > 0)
                .map(([key, count]) => (
                  <Metric
                    key={key}
                    label={data.reasons[key] ?? key}
                    value={num(count)}
                  />
                ))}
              <button
                type="button"
                onClick={() => nav.open(`signals:${data.variant}`)}
              >
                Einzelereignisse öffnen →
              </button>
            </Box>
            <Box title="Ergebnis in SOL">
              <Metric
                label="Brutto"
                value={<Money value={f.gross} digits={4} />}
              />
              {(
                [
                  ["Handelsgebühren", f.trading],
                  ["Netzwerkgebühren", f.network],
                  ["Prioritätsgebühren", f.priority],
                  ["Slippage (Annahme)", f.slippage],
                  ["Preiswirkung", f.impact],
                ] as const
              ).map(([label, value]) => (
                <Metric
                  key={label}
                  label={label}
                  value={
                    value === undefined ? "–" : `−${sol(Math.abs(value), 4)}`
                  }
                />
              ))}
              <Metric
                label="Netto"
                value={<Money value={f.net} digits={4} />}
              />
              <Metric
                label="Ohne größten Gewinn"
                value={<Money value={f.without_top1} digits={4} />}
              />
              <Metric
                label="Ohne die drei größten"
                value={<Money value={f.without_top3} digits={4} />}
              />
              <Metric
                label="Median je Position"
                value={<Money value={f.median} digits={4} />}
              />
              <Metric label="Profitfaktor" value={ratio(f.profit_factor)} />
              <Metric label="Größter Rückgang" value={sol(f.max_drawdown, 4)} />
              <Metric
                label="Längste Verlustserie"
                value={f.losing_streak ?? "–"}
              />
              <Metric
                label="Kapital gleichzeitig gebunden"
                value={sol(f.peak_capital, 2)}
              />
              {open > 0 ? (
                <div className="sr-note">
                  {num(open)} Einstiege haben keinen belegten Ausstieg. Rechnet
                  man sie als Totalverlust, ergibt sich{" "}
                  <b>{signed(data.worst_case_net)} SOL</b>.
                </div>
              ) : null}
            </Box>
            <Box title="Varianten der Regel">
              <SummaryTable
                caption="Varianten"
                first="Variante"
                rows={data.variants.map((v) => ({
                  key: v.code,
                  name: `${v.name}${v.primary ? " (Hauptfall)" : ""}`,
                  note: v.rule,
                  item: v,
                }))}
              />
              <p className="sr-muted">
                Der Hauptfall stand vor der Auswertung fest. Die übrigen
                Varianten zeigen nur die Empfindlichkeit.{" "}
                {data.variants.some((v) => v.positive_after_multiple_testing)
                  ? "Nach Korrektur für Mehrfachtests bleibt mindestens eine Variante positiv."
                  : `Nach Korrektur für ${data.tested_variants} Tests ist keine Variante belastbar positiv.`}
              </p>
            </Box>
            <Box title="Zeitversatz">
              <SummaryTable
                caption="Ergebnis je Zeitversatz"
                first="Versatz"
                rows={data.delays.map((d) => ({
                  key: String(d.delay),
                  name: `${d.delay} s`,
                  item: d,
                }))}
              />
              <button type="button" onClick={() => nav.open("sensitivity")}>
                Identische Fälle vergleichen →
              </button>
            </Box>
            <Box title="Ausstiege">
              <SummaryTable
                caption="Ergebnis je Ausstiegsregel"
                first="Ausstieg"
                rows={data.exits.map((e) => ({
                  key: e.code,
                  name: `${e.name}${e.primary ? " (Hauptfall)" : ""}`,
                  note: e.rule,
                  item: e,
                }))}
              />
              <PathFacts path={data.path} />
            </Box>
            {Object.entries(data.groups).map(([name, rows]) => (
              <Box key={name} title={GROUPS[name] ?? name}>
                {rows.map((r) => (
                  <Metric
                    key={r.group}
                    label={code(r.group)}
                    hint={`${num(r.positions)} Positionen, ${num(r.tokens)} Token`}
                    value={<Money value={r.net} digits={4} />}
                  />
                ))}
              </Box>
            ))}
            {data.tokens.length ? (
              <Box title="Größte Beiträge">
                {data.tokens.slice(0, 5).map((t) => (
                  <Metric
                    key={t.address}
                    label={
                      <TokenButton
                        mint={t.address}
                        onOpen={(mint) =>
                          nav.open(`signals:${data.variant}`, { token: mint })
                        }
                      />
                    }
                    hint={`Token · ${num(t.positions)} Positionen`}
                    value={<Money value={t.net} digits={4} />}
                  />
                ))}
                {data.wallets.slice(0, 5).map((w) => (
                  <Metric
                    key={w.address}
                    label={
                      <WalletButton
                        address={w.address}
                        onOpen={(address) => nav.open(`wallet:${address}`)}
                      />
                    }
                    hint={`Wallet · ${num(w.positions)} Positionen`}
                    value={<Money value={w.net} digits={4} />}
                  />
                ))}
              </Box>
            ) : null}
            <Box title="Stand der Prüfung">
              <p>
                {data.validation_verdict === "SUPPORTED"
                  ? "Die unabhängige Prüfung stützt diese Strategie."
                  : "Alle Werte sind explorativ. Die unabhängige Prüfung läuft auf später beobachteten Daten."}
              </p>
              <button type="button" onClick={() => nav.open("validation")}>
                Validierung öffnen →
              </button>
            </Box>
          </>
        );
      }}
    </Kept>
  );
}

function PathFacts({
  path,
}: {
  path: Extract<StrategyDetail, { available: true }>["path"];
}) {
  if (!path.positions) return null;
  return (
    <>
      <h3>Verlauf nach dem Einstieg (nur rückblickend)</h3>
      <Metric
        label="Bester Stand, Median"
        hint={`nach ${duration(path.mfe_at_median)}`}
        value={
          <span data-tone={tone(path.mfe_median)}>
            {signedShare(path.mfe_median)}
          </span>
        }
      />
      <Metric
        label="Schlechtester Stand, Median"
        hint={`nach ${duration(path.mae_at_median)}`}
        value={
          <span data-tone={tone(path.mae_median)}>
            {signedShare(path.mae_median)}
          </span>
        }
      />
      {(path.by_hold ?? []).map((h) => (
        <Metric
          key={h.seconds}
          label={`Kursänderung nach ${h.seconds} s, Median`}
          hint={`${num(h.n)} Positionen mit belegtem Kurs`}
          value={
            <span data-tone={tone(h.median)}>{signedShare(h.median)}</span>
          }
        />
      ))}
      <p className="sr-muted">
        Diese Werte kennt man erst hinterher. Keine Ausstiegsregel ist daran
        angepasst. {num(path.complete ?? 0)} von {num(path.positions)} Verläufen
        sind über 300 s vollständig.
      </p>
    </>
  );
}
