"use client";
import { useEffect, useRef, useState, type ReactNode } from "react";
import Link from "next/link";
import { X } from "lucide-react";
import { short } from "@/lib/cockpit";
import { signed, share, sol } from "@/lib/strategy";
import {
  atLeast,
  CLASSES,
  decimal,
  only,
  PHASES,
  SAMPLE,
  SECURITY,
  signalPath,
  span,
  stamp,
  STATUS,
  TABS,
  tokenName,
  type Answer,
  type Detail,
  type Gate,
  type Scenario,
  type Settled,
  type Tab,
  type Tally,
  type Timing,
} from "@/lib/signals";
import { Segments } from "../strategy/parts";
import { Course } from "./charts";
import {
  Amount,
  Kept,
  Row,
  Select,
  StateBadge,
  StatusBadge,
  StrategyText,
  useLive,
  WatchButton,
  type Nav,
} from "./parts";
import { PREFER, prefer } from "./performance";
import { VENUE } from "./radar";

// The side panel of one signal: a modal dialog, closed by Escape, the backdrop
// or the button. Its state is the URL, so a link opens the same signal and tab.
export function SignalPanel({ signal, nav }: { signal: string; nav: Nav }) {
  const ref = useRef<HTMLDialogElement>(null);
  const polled = useLive<Answer<Detail>>(signalPath(`signals/${signal}`));
  useEffect(() => {
    const dialog = ref.current;
    if (!dialog || dialog.open) return;
    // jsdom has no showModal; the attribute keeps the content reachable there.
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
    // Closing gives the focus back to the row or point that opened the panel.
    return () => {
      if (typeof dialog.close === "function") dialog.close();
    };
  }, []);
  const close = () => nav.set({ signal: "", reiter: "" });
  return (
    <dialog
      ref={ref}
      className="sr-drawer si-drawer"
      aria-label="Signal im Detail"
      onCancel={(event) => {
        event.preventDefault();
        close();
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) close();
      }}
    >
      <div className="sr-drawer-body">
        <button
          type="button"
          className="sr-icon si-close"
          aria-label="Schließen"
          onClick={close}
        >
          <X size={20} aria-hidden="true" />
        </button>
        <Kept<Detail> polled={polled} what="Signal">
          {(detail) => (
            <>
              <Head detail={detail} />
              <div className="si-tabs" role="tablist" aria-label="Signaldetail">
                {TABS.map(([key, text], index) => (
                  <button
                    key={key}
                    type="button"
                    role="tab"
                    id={`si-tab-${key}`}
                    aria-selected={nav.tab === key}
                    aria-controls="si-tabpanel"
                    tabIndex={nav.tab === key ? 0 : -1}
                    onClick={() =>
                      nav.set({ reiter: key === "overview" ? "" : key })
                    }
                    onKeyDown={(event) => {
                      const step =
                        event.key === "ArrowRight"
                          ? 1
                          : event.key === "ArrowLeft"
                            ? -1
                            : 0;
                      if (!step) return;
                      const next =
                        TABS[(index + step + TABS.length) % TABS.length][0];
                      nav.set({ reiter: next === "overview" ? "" : next });
                      document.getElementById(`si-tab-${next}`)?.focus();
                    }}
                  >
                    {text}
                  </button>
                ))}
              </div>
              <div
                id="si-tabpanel"
                role="tabpanel"
                aria-labelledby={`si-tab-${nav.tab}`}
                className="si-tabpanel"
              >
                <Content tab={nav.tab} detail={detail} nav={nav} />
              </div>
            </>
          )}
        </Kept>
      </div>
    </dialog>
  );
}

function Content({ tab, detail, nav }: { tab: Tab; detail: Detail; nav: Nav }) {
  if (tab === "evidence") return <Evidence detail={detail} nav={nav} />;
  if (tab === "scenario") return <ScenarioTab detail={detail} />;
  if (tab === "agents") return <Agents detail={detail} />;
  return <OverviewTab detail={detail} nav={nav} />;
}

// When the content of a card was known.
const KNOWN = {
  before: ["beim Signal bekannt", "ok"],
  decided: ["bis zur Entscheidung bekannt", "ok"],
  after: ["erst danach bekannt", "later"],
} as const;

function Card({
  title,
  kind,
  children,
}: {
  title: ReactNode;
  kind?: keyof typeof KNOWN;
  children: ReactNode;
}) {
  return (
    <section className="sr-box" data-time={kind}>
      <header>
        <h2>{title}</h2>
        {kind ? (
          <span className="si-badge" data-kind={KNOWN[kind][1]}>
            {KNOWN[kind][0]}
          </span>
        ) : null}
      </header>
      {children}
    </section>
  );
}

function Head({ detail }: { detail: Detail }) {
  const { signal, candidate, decision } = detail;
  const expected = decision?.expected;
  return (
    <header className="si-detail-head">
      <div className="si-title">
        <WatchButton mint={signal.mint} name={tokenName(signal)} />
        <h1>{signal.name || tokenName(signal)}</h1>
        <StateBadge column={signal.column} text={signal.state_name} />
        {signal.is_fixture ? (
          <span className="si-badge" data-kind="open">
            Testdaten
          </span>
        ) : null}
      </div>
      <p className="sr-mono sr-break">{signal.mint}</p>
      <p>
        {VENUE[candidate.market.venue] ?? candidate.market.venue} · Token-Alter{" "}
        {candidate.market.age_basis === "AT_LEAST" ? "mindestens " : ""}
        {span(candidate.market.age_seconds)} · {CLASSES[signal.market_class]}
      </p>
      <StrategyText id={signal.strategy} />
      <div className="sr-stats si-stats">
        <Stat label="Score">
          {decimal(signal.score)} / {signal.possible ?? "–"}
        </Stat>
        <Stat label="Vergleichsfälle">{signal.cases}</Stat>
        <Stat label="Erwartung netto">
          <Amount value={signal.expected} />
        </Stat>
        <Stat label="Unsicherheit (90 %), SOL">
          {expected?.low === null || expected?.low === undefined
            ? "nicht berechenbar"
            : `${signed(expected.low, 4)} bis ${signed(expected.high, 4)}`}
        </Stat>
        <Stat label="Signal">{stamp(signal.signal_at)}</Stat>
        <Stat label="Berechnet">{stamp(detail.computed_at)}</Stat>
      </div>
    </header>
  );
}

function Stat({ label, children }: { label: string; children: ReactNode }) {
  return (
    <span className="sr-stat">
      <small>{label}</small>
      <b>{children}</b>
    </span>
  );
}

const TRIGGER: Record<string, string> = {
  WALLET: "Wallet verkaufte",
  REVERSAL: "Konsens drehte",
  TREND: "Trend brach",
  LIQUIDITY: "Liquidität fiel",
  STOP: "Verlustgrenze erreicht",
  PROFIT: "Gewinnziel erreicht",
  TRAIL: "nachgezogene Grenze erreicht",
  MAX_HOLD: "längste Haltedauer erreicht",
};

function settledText(result: Settled): string {
  if (result.status === "PROVEN") return "belegt";
  if (result.status === "PENDING") return "noch offen";
  return `nicht belegt: ${result.reason ?? "kein Kurs"}`;
}

const REACHABLE = {
  YES: "Ja",
  NO: "Nein",
  UNKNOWN: "Unbekannt",
} as const;

// How well a moment is known; an assumption is never shown as a proof.
const BASIS: Record<string, string> = {
  PROVEN: "belegt",
  BOUNDED: "durch Schranken belegt",
  ESTIMATED: "geschätzt",
  SIMULATED: "simuliert",
  UNKNOWN: "unbekannt",
  CONTRADICTORY: "widersprüchlich",
};
const PROOF = ["PROVEN", "BOUNDED"];
const ORDER: Record<string, string> = {
  ADMISSIBLE: "ja, belegt",
  INADMISSIBLE: "nein, der Beleg kam später",
  NOT_PROVEN: "nicht belegt",
};

// The way of the signal up to its first decision, and whether an entry was possible.
function TimingCard({
  timing,
  decisions,
}: {
  timing: Timing;
  decisions: Detail["decisions"];
}) {
  // The stored order is not relied on: the lowest number is the first decision.
  const later = [...decisions].sort((a, b) => a.seq - b.seq).slice(1);
  const qualified = later.find((one) => one.state === "PAPER_SIGNAL");
  const left = timing.left_when_stored;
  return (
    <Card title="Zeitlicher Ablauf bis zur ersten Entscheidung">
      {later.length ? (
        <p className="sr-muted">
          {later.length === 1
            ? "Eine weitere Entscheidung folgte. "
            : `${later.length} weitere Entscheidungen folgten. `}
          Alle Angaben hier gelten für die erste.
          {qualified
            ? ` Qualifiziert hat erst Nummer ${qualified.seq}, gespeichert frühestens ${exact(qualified.recorded_at)}.`
            : ""}
        </p>
      ) : null}
      <p>
        {timing.labels.map((label) => (
          <span
            key={label.key}
            className="si-badge"
            data-kind={
              label.key === "IN_TIME"
                ? "ok"
                : label.key === "UNCERTAIN"
                  ? "open"
                  : "later"
            }
          >
            {label.text}
          </span>
        ))}
      </p>
      <Row label="Ereignis auf der Kette">{exact(timing.event_at)}</Row>
      <Row label="Letzter genutzter Trade empfangen">
        {exact(timing.received_at)}
      </Row>
      <Row label="Erkannt, frühestens">{exact(timing.detected_at)}</Row>
      <Row label="Trade, Marktbewertung und Sicherheit spätestens lesbar ab">
        {exact(timing.evidence_at)} ({BASIS[timing.evidence_basis] ?? "offen"})
        <small>
          Hier nicht geprüft:{" "}
          {(timing.evidence_unchecked ?? ["andere Belege"]).join(", ")}
        </small>
      </Row>
      <Row label="Entscheidung gespeichert">
        {timing.stored_by && timing.stored_by !== timing.stored_at
          ? `zwischen ${exact(timing.stored_at)} und ${exact(timing.stored_by)}`
          : exact(timing.stored_at)}{" "}
        ({BASIS[timing.stored_basis] ?? "offen"})
      </Row>
      <Row label="Beleg vor der Entscheidung">
        {timing.order === "ADMISSIBLE" && !PROOF.includes(timing.basis)
          ? `nicht belegt, ${BASIS[timing.basis] ?? "Güte unbekannt"}: ${timing.basis_text ?? "ohne nähere Angabe"}`
          : (ORDER[timing.order] ?? "nicht bestimmbar")}
      </Row>
      <Row label="Im Dashboard sichtbar">
        {timing.visible_at ? exact(timing.visible_at) : "nicht aufgezeichnet"}
      </Row>
      <Row label="Restgültigkeit bei Speicherung, mindestens">
        {left === null
          ? "unbekannt"
          : left < 0
            ? `keine, seit mindestens ${atLeast(-left)} abgelaufen`
            : atLeast(left)}
      </Row>
      {timing.proofs.map((proof) => (
        <Row key={proof.name} label={proof.name}>
          <StatusBadge
            status={proof.status}
            text={
              proof.reason === "WINDOW_NOT_PROVEN"
                ? "Geprüft, nicht belegt"
                : (SECURITY[proof.status] ?? proof.status)
            }
          />
        </Row>
      ))}
      <Row
        label={`Modellierter Einstieg der Auswertung (${timing.delay} s nach ihrem Beginn)`}
      >
        {exact(timing.modelled_entry_at)}
      </Row>
      <Row
        label={`Frühester belegter Einstieg (Speicherung + ${timing.delay} s)`}
      >
        {exact(timing.earliest_entry_at)}
      </Row>
      <Row label="Einordnung">{timing.class_text ?? "nicht angegeben"}</Row>
      <Row label="Einstieg erreichbar">
        {REACHABLE[timing.reachable]}
        {timing.reasons.length ? ` (${timing.reasons.join("; ")})` : ""}
      </Row>
      {timing.slowest ? (
        <Row label="Längster belegter Abschnitt">
          {timing.slowest.text}: {span(timing.slowest.seconds)}
        </Row>
      ) : null}
    </Card>
  );
}

const exact = (value: string | null | undefined) =>
  value === null || value === undefined
    ? "unbekannt"
    : new Date(value).toLocaleString("de-DE", {
        timeZone: "Europe/Berlin",
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });

function OverviewTab({ detail, nav }: { detail: Detail; nav: Nav }) {
  const { signal, candidate, outcome, plan } = detail;
  const primary = outcome?.primary;
  // The decision itself; what became of the signal later stands below.
  const decided = detail.decisions.at(-1);
  const qualified = detail.history.some((x) => x.state === "PAPER_SIGNAL");
  return (
    <>
      <Card title="Entscheidung" kind="decided">
        <p className="si-verdict">
          {decided ? (
            <>
              <b>{decided.state_name}.</b> {decided.reason}
            </>
          ) : (
            "Noch nicht entschieden."
          )}
        </p>
        <Row label="Sicherheitsstatus">
          <StatusBadge
            status={signal.security}
            text={SECURITY[signal.security] ?? signal.security}
          />
        </Row>
        <Row label="Liquidität">
          {sol(candidate.market.liquidity_lamports, 2)} SOL
          {candidate.market.liquidity_usd === null
            ? " (in USD nicht belegt)"
            : ` (${decimal(candidate.market.liquidity_usd, 0)} USD)`}
        </Row>
        <Row label="Wallets / unabhängige Gruppen">
          {signal.wallets === null
            ? "für diese Strategie nicht verwendet"
            : `${signal.wallets} / ${signal.groups}`}
        </Row>
        <Row label="Kauf und Verkauf von 0,10 SOL kosten">
          {candidate.execution.round_trip_cost === null
            ? "nicht berechenbar"
            : `${sol(candidate.execution.round_trip_cost, 4)} SOL`}
        </Row>
        <Row label="Preiswirkung beim Einstieg">
          {share(candidate.execution.impact, 2)}
        </Row>
        <Row label="Grundlage der Erwartung">{expectedScope(detail)}</Row>
        <Row label="Gültig bis">{stamp(signal.valid_until)}</Row>
        <Row label="Entschieden">
          {stamp(signal.decided_at)}
          {signal.mode === "RECONSTRUCTED" ? " (nachträglich berechnet)" : ""}
        </Row>
        <h3>Ungültig, wenn</h3>
        <ul className="si-list">
          {plan.invalidation.map((text) => (
            <li key={text}>{text}</li>
          ))}
        </ul>
        <button
          type="button"
          className="sr-link"
          onClick={() => nav.set(only({ strategy: signal.strategy }), true)}
        >
          Alle Signale der Strategie {signal.strategy}
        </button>
      </Card>
      {detail.timing ? (
        <TimingCard timing={detail.timing} decisions={detail.decisions} />
      ) : null}
      <Card title="Kurs vor und nach dem Signal">
        <Course
          before={detail.price_before}
          after={outcome?.path ?? []}
          settled={primary}
          baseAt={outcome?.base_at}
          signalAt={signal.signal_at}
        />
      </Card>
      <Card title="Hypothetisches Ergebnis" kind="after">
        {!qualified ? (
          <p className="sr-muted">
            Aus diesem Signal wurde keine Paper-Position. Die Werte zeigen nur,
            was ein Einstieg ergeben hätte.
          </p>
        ) : null}
        <Row label="Einstieg">
          {plan.entry}: {stamp(primary?.entry_at)}
        </Row>
        <Row label="Ausstieg">
          {plan.exit}: {stamp(primary?.exit_at)}
        </Row>
        {primary?.parts ? (
          <>
            <Row label="Haltedauer">{span(primary.hold)}</Row>
            <Row label="Brutto">
              <Amount value={primary.parts.gross} />
            </Row>
            <Row label="Kosten">
              {sol(primary.parts.gross - primary.parts.net, 4)} SOL
            </Row>
            <Row label="Netto">
              <Amount value={primary.parts.net} />
            </Row>
          </>
        ) : (
          <Row label="Ergebnis">
            {primary ? settledText(primary) : "noch nicht berechnet"}
          </Row>
        )}
        {outcome ? (
          <details>
            <summary>Alle Ausstiegsregeln</summary>
            <div className="ck-table-wrap">
              <table>
                <thead>
                  <tr>
                    <th scope="col">Regel</th>
                    <th scope="col">Stand</th>
                    <th scope="col" className="ck-num">
                      Haltedauer
                    </th>
                    <th scope="col" className="ck-num">
                      Netto (SOL)
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(outcome.exits).map(([key, result]) => (
                    <tr key={key}>
                      <td>{EXIT_NAMES[key] ?? key}</td>
                      <td>
                        {settledText(result)}
                        {result.trigger
                          ? `, ${TRIGGER[result.trigger] ?? result.trigger}`
                          : ""}
                      </td>
                      <td className="ck-num">{span(result.hold)}</td>
                      <td className="ck-num">{signed(result.parts?.net, 4)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        ) : null}
      </Card>
      <Card title="Verlauf der Zustände">
        <ol className="si-history">
          {detail.history.map((step, index) => (
            <li key={index}>
              <b>{step.state_name}</b> <span>{stamp(step.at)}</span>
              <small>{step.reason}</small>
            </li>
          ))}
        </ol>
      </Card>
      {detail.same_opportunity.length > 0 ? (
        <Card title="Dieselbe Gelegenheit">
          <p className="sr-muted">
            Andere Signale im selben Markt und Zeitfenster. In jeder Auswertung
            zählt nur das erste.
          </p>
          <ul className="si-list">
            {detail.same_opportunity.map((item) => (
              <li key={item.key}>
                <button
                  type="button"
                  className="sr-link"
                  onClick={() => nav.set({ signal: item.key }, true)}
                >
                  Strategie {item.strategy}, {stamp(item.signal_at)},{" "}
                  {item.state_name}
                </button>
              </li>
            ))}
          </ul>
        </Card>
      ) : null}
    </>
  );
}

function expectedScope(detail: Detail): string {
  const found = detail.decision?.expected;
  if (!found || found.cases === 0) return "keine früheren Fälle";
  return `${found.cases} Fälle in ${found.tokens} Token, ${scopeText(found.scope)}`;
}
const scopeText = (scope: string) =>
  scope === "ALL" ? "alle Marktklassen" : (CLASSES[scope] ?? scope);

const EXIT_NAMES: Record<string, string> = {
  T30: "nach 30 s",
  T60: "nach 1 min",
  T300: "nach 5 min",
  T900: "nach 15 min",
  T1800: "nach 30 min",
  T3600: "nach 60 min",
  T14400: "nach 4 h",
  T86400: "nach 24 h",
  WALLET: "Wallet verkauft",
  REVERSAL: "Konsens dreht",
  TREND: "Trendbruch",
  LIQUIDITY: "Liquiditätsverlust",
  STOP: "Verlustgrenze −20 %",
  PROFIT: "Gewinnziel +25 %",
  TRAIL: "Nachgezogene Grenze",
};

function tally(value: Tally | null): string {
  if (value === null) return "nicht belegt";
  return `${value.active} von ${value.of} aktiv${value.unknown ? `, ${value.unknown} nicht beobachtet` : ""}`;
}

const REASON: Record<string, string> = {
  NOT_CHECKED: "vor dem Signal nie geprüft",
  EXPIRED: "Prüfung war abgelaufen",
  ONLY_LATER_EVIDENCE: "Prüfung lag erst später vor",
  HOLDER_CONCENTRATION: "Bestand liegt bei wenigen Haltern",
  CREATOR_SOLD: "Creator hat verkauft",
  CREATOR_UNKNOWN: "Creator nicht bekannt",
  CREATOR_COURSE_NOT_PROVEN: "Creator-Trades nicht lückenlos belegt",
  RECORDED_LATER: "erst nachträglich aufgezeichnet",
  WINDOW_NOT_PROVEN: "5 Minuten davor nicht lückenlos belegt",
  DOMINANT_BUYER: "ein Käufer dominiert",
  ROUND_TRIPS: "viele Käufe und Verkäufe derselben Wallets",
  ONE_GROUP: "alle Wallets gehören zu einer Gruppe",
  UNSUPPORTED_MARKET: "Handelsplatz nicht unterstützt",
  CURVE_LIMIT: "Kurve kurz vor der Migration",
  FEE_TIER_UNKNOWN: "Gebührenstufe unbekannt",
  NO_USD_REFERENCE: "kein belegter USD-Kurs",
  REFERENCE_NOT_PROVEN: "Vergleichsstunde nicht lückenlos belegt",
  IMPORTED_LATER: "Vorgeschichte war damals noch nicht bekannt",
  NOT_POSITIVE: "Vorgeschichte nicht positiv",
  SHORT: "weniger als 3 geschlossene Positionen",
  NONE: "keine Vorgeschichte",
};

const KIND: Record<string, string> = {
  ...VENUE,
  STANDARD: "Standardkurve",
  MAYHEM: "Mayhem-Kurve",
  PUMP_AMM_VERIFIED: "belegter PumpSwap-Pool",
  UNKNOWN: "unbekannt",
};

// What a check measured, in the unit of its own condition.
export function measured(gate: Gate): string | null {
  const { key, value } = gate;
  if (value === null || value === undefined) return null;
  if (typeof value === "object" && !Array.isArray(value)) {
    const facts = value as Record<string, unknown>;
    const parts: string[] = [];
    if (key === "creator") {
      if (typeof facts.sold === "boolean")
        parts.push(
          facts.sold ? "Verkauf aufgezeichnet" : "kein Verkauf aufgezeichnet",
        );
      if (typeof facts.among_top === "boolean")
        parts.push(
          facts.among_top
            ? "unter den größten Haltern"
            : "nicht unter den größten Haltern",
        );
    } else if (key === "manipulation") {
      if (typeof facts.top_buyer_share === "number")
        parts.push(`größter Käufer ${share(facts.top_buyer_share)}`);
      if (typeof facts.round_trip_share === "number")
        parts.push(`Hin-und-her ${share(facts.round_trip_share)}`);
    } else if (key === "positive")
      parts.push(`${facts.positive} positiv, ${facts.unclear} ungeklärt`);
    else if ("active" in facts)
      parts.push(`${facts.active} aktiv, ${facts.unknown} nicht beobachtet`);
    return parts.join(", ") || null;
  }
  if (typeof value === "number") {
    if (key === "liquidity") return `${sol(value, 2)} SOL`;
    if (key === "exit") return `${sol(value, 4)} SOL Gesamtkosten`;
    if (key === "costs") return `${share(value)} Preiswirkung`;
    if (key === "age") return span(value);
    if (key === "data") return `${value} s`;
    if (key === "volume") return `${decimal(value, 1)}-fach`;
    if (key === "activity") return `${value} Trades`;
    return String(value);
  }
  if (key === "limits") return share(Number(value));
  if (key === "venue") return KIND[String(value)] ?? String(value);
  if (key === "history")
    return value === "POSITIVE" ? "positive Vorgeschichte" : null;
  if (key === "security") return null; // its reason says it
  return String(value);
}

function gateValue(gate: Gate): string {
  const why =
    gate.reason && gate.status !== "PASS"
      ? gate.reason.split(",").map((code) => REASON[code] ?? code)
      : [];
  return [measured(gate), ...why].filter(Boolean).join(", ") || "nicht belegt";
}

function Evidence({ detail, nav }: { detail: Detail; nav: Nav }) {
  const { candidate, decision, signal } = detail;
  const { market, security, features } = candidate;
  const number = (key: string) =>
    typeof features[key] === "number" ? (features[key] as number) : null;
  const known = market.market_intelligence?.status;
  // The group carries the address of one member; alone, that is the wallet itself.
  const grouped = (group: string) =>
    candidate.wallets.filter((x) => x.group === group).length > 1;
  const own = candidate.wallets.filter((x) => detail.profiles[x.address]);
  const back = `/solana/signal-intelligence?signal=${signal.key}&reiter=evidence`;
  return (
    <>
      <Card title="Markt" kind="before">
        <Row label="Token-Alter">
          {market.age_basis === "AT_LEAST" ? "mindestens " : ""}
          {span(market.age_seconds)}
        </Row>
        <Row label="Marktklasse / Phase">
          {CLASSES[market.market_class]} / {PHASES[market.phase]}
        </Row>
        <Row label="5-Minuten-Intervalle, letzte Stunde">
          {tally(market.steps)}
        </Row>
        <Row label="Stunden, letzter Tag">{tally(market.hours)}</Row>
        <Row label="Liquidität">{sol(market.liquidity_lamports, 2)} SOL</Row>
        <Row label="Volumen im Fenster">{sol(number("volume"), 2)} SOL</Row>
        <Row label="Volumen gegenüber davor">
          {number("volume_ratio") === null
            ? "nicht belegt"
            : `${decimal(number("volume_ratio"), 2)}-fach`}
        </Row>
        <Row label="Größter Käufer">{share(number("top_buyer_share"))}</Row>
        {known === "AVAILABLE" ? null : (
          <p className="sr-muted">
            Vor diesem Signal lag keine aktuelle Bewertung aus Market
            Intelligence vor. Sie fehlt und wird nicht ersetzt.
          </p>
        )}
        <p>
          <Link href={`/solana/market-intelligence?token=${signal.mint}`}>
            Token in Market Intelligence ansehen (heutiger Stand) →
          </Link>
        </p>
        <button
          type="button"
          className="sr-link"
          onClick={() => nav.set(only({ q: signal.mint }), true)}
        >
          Alle Signale dieses Tokens ({detail.signals_of_token})
        </button>
      </Card>
      <Card title="Wallets und Gruppen" kind="before">
        {candidate.wallets.length === 0 ? (
          <p className="sr-muted">
            Diese Strategie verwendet nicht, wer handelt.
          </p>
        ) : (
          <div className="ck-table-wrap ck-stacked">
            <table>
              <thead>
                <tr>
                  <th scope="col">Wallet</th>
                  <th scope="col">Vermutete Gruppe</th>
                  <th scope="col" className="ck-num">
                    Gekauft
                  </th>
                  <th scope="col" className="ck-num">
                    Fälle davor
                  </th>
                  <th scope="col" className="ck-num">
                    Netto davor
                  </th>
                  <th scope="col">Signale</th>
                </tr>
              </thead>
              <tbody>
                {candidate.wallets.map((wallet) => (
                  <tr key={wallet.address}>
                    <td data-label="Wallet">
                      <Link
                        className="sr-mono"
                        title={wallet.address}
                        href={`/solana/wallets?wallet=${wallet.address}&zurueck=${encodeURIComponent(back)}`}
                      >
                        {short(wallet.address)}
                      </Link>
                    </td>
                    <td data-label="Vermutete Gruppe" className="sr-mono">
                      {!grouped(wallet.group) ? (
                        "allein"
                      ) : BASE58.test(wallet.group) ? (
                        <Link
                          title={`Bezugswallet der Gruppe: ${wallet.group}`}
                          href={`/solana/wallets?wallet=${wallet.group}&zurueck=${encodeURIComponent(back)}`}
                        >
                          {short(wallet.group)}
                        </Link>
                      ) : (
                        short(wallet.group)
                      )}
                    </td>
                    <td data-label="Gekauft" className="ck-num">
                      {sol(wallet.bought_lamports, 3)}
                    </td>
                    <td data-label="Fälle davor" className="ck-num">
                      {wallet.known_then
                        ? wallet.prior_closed
                        : "erst später bekannt"}
                    </td>
                    <td data-label="Netto davor" className="ck-num">
                      {wallet.prior_closed === 0 || !wallet.known_then
                        ? "–"
                        : signed(wallet.prior_net, 3)}
                    </td>
                    <td data-label="Signale">
                      <button
                        type="button"
                        className="sr-link"
                        onClick={() =>
                          nav.set(only({ wallet: wallet.address }), true)
                        }
                      >
                        anzeigen
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <p className="sr-muted">
          Gruppen sind vermutet: gemeinsame Käufe im selben Block oder
          dokumentierte Hinweise. Sie beweisen keine gemeinsame Person.
        </p>
      </Card>
      {own.length > 0 ? (
        <Card title="Profile der Wallets" kind="after">
          <div className="ck-table-wrap ck-stacked">
            <table>
              <thead>
                <tr>
                  <th scope="col">Wallet</th>
                  <th scope="col" className="ck-num">
                    Positionen
                  </th>
                  <th scope="col">Bevorzugt Alter</th>
                  <th scope="col">Bevorzugt Liquidität</th>
                  <th scope="col" className="ck-num">
                    Hält typisch
                  </th>
                  <th scope="col">Eigene Ergebnisse</th>
                </tr>
              </thead>
              <tbody>
                {own.map(({ address }) => {
                  const profile = detail.profiles[address];
                  return (
                    <tr key={address}>
                      <td data-label="Wallet" className="sr-mono">
                        {short(address)}
                      </td>
                      <td data-label="Positionen" className="ck-num">
                        {profile.positions}
                      </td>
                      <td data-label="Bevorzugt Alter">
                        {prefer(profile.age)}
                      </td>
                      <td data-label="Bevorzugt Liquidität">
                        {prefer(profile.liquidity)}
                      </td>
                      <td data-label="Hält typisch" className="ck-num">
                        {span(profile.hold)}
                      </td>
                      <td data-label="Eigene Ergebnisse">
                        {PREFER[profile.stability] ?? "unbekannt"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="sr-muted">
            Stand {stamp(detail.profiles_at)}, über alle aufgezeichneten
            Positionen. Nicht Teil der Entscheidung.
          </p>
        </Card>
      ) : null}
      <Card title="Pflichtprüfungen" kind="decided">
        <ul className="si-gates">
          {(decision?.gates ?? []).map((gate) => (
            <li key={gate.key}>
              <span>
                <b>{gate.name}</b>
                <small>Verlangt: {gate.needed}</small>
                <small>
                  Gemessen: {gateValue(gate)} · Quelle {gate.source}
                  {gate.at ? `, ${stamp(gate.at)}` : ""}
                </small>
              </span>
              <StatusBadge
                status={gate.status}
                text={STATUS[gate.status] ?? gate.status}
              />
            </li>
          ))}
        </ul>
      </Card>
      <Card title="Zusammensetzung des Scores" kind="decided">
        {(decision?.components ?? []).map((part) => (
          <details key={part.key} className="si-component">
            <summary>
              <span>{part.name}</span>
              <span className="si-meter" aria-hidden="true">
                <i
                  style={{
                    width: `${part.applies && part.of ? (part.points / part.of) * 100 : 0}%`,
                  }}
                />
              </span>
              <b>
                {part.applies
                  ? `${decimal(part.points)} / ${part.of}`
                  : "entfällt"}
              </b>
            </summary>
            {part.parts.map((item) => (
              <Row
                key={item.name}
                label={
                  <>
                    {item.name} <small>{item.formula}</small>
                  </>
                }
              >
                {item.missing
                  ? "Beleg fehlt"
                  : `${decimal(item.points)} / ${item.of}`}
              </Row>
            ))}
            <small>
              Quelle {part.source}, Stand {stamp(part.at)}
            </small>
          </details>
        ))}
        <p className="sr-muted">
          Fehlende Belege geben keine Punkte. Ein hoher Score hebt keine
          Pflichtprüfung auf und ist keine Gewinnwahrscheinlichkeit.
        </p>
      </Card>
      <Card title="Quellen und Zeitpunkte" kind="before">
        <Row label="Marktdaten">
          {market.provenance.source}, bekannt{" "}
          {stamp(market.provenance.available_at)}
        </Row>
        <Row label="Sicherheit">
          {security.provenance.source}, gemessen{" "}
          {stamp(security.provenance.measured_at)}
        </Row>
        <Row label="Datenreihe">{SAMPLE[signal.sample] ?? signal.sample}</Row>
        <Row label="Regelversion">
          <span className="sr-mono">{detail.rules_version}</span>
        </Row>
      </Card>
    </>
  );
}

const BASE58 = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
const DELAYS = [5, 15, 30, 60, 120] as const;
const SIZES = [50_000_000, 100_000_000, 250_000_000, 500_000_000] as const;

function ScenarioTab({ detail }: { detail: Detail }) {
  const [delay, setDelay] = useState("30");
  const [size, setSize] = useState("100000000");
  const [cost, setCost] = useState("standard");
  const [exit, setExit] = useState("T60");
  const polled = useLive<Answer<Scenario>>(
    signalPath(
      `signals/${detail.signal.key}/scenario`,
      new URLSearchParams({ delay, size, cost, exit }).toString(),
    ),
    null,
  );
  return (
    <>
      <Card title="Annahmen">
        <div className="si-assume">
          <span>Einstieg nach</span>
          <Segments
            label="Einstiegsverzögerung"
            options={DELAYS.map((x) => [String(x), `${x} s`] as const)}
            value={delay}
            onChange={setDelay}
          />
          <span>Einsatz in SOL</span>
          <Segments
            label="Positionsgröße"
            options={SIZES.map((x) => [String(x), sol(x, 2)] as const)}
            value={size}
            onChange={setSize}
          />
        </div>
        <div className="si-assume">
          <Select
            label="Ausstieg"
            value={exit}
            options={EXIT_NAMES}
            onChange={setExit}
          />
          <Select
            label="Kosten"
            value={cost}
            options={{
              standard: "Standard (1 % Slippage)",
              stress: "Erhöht (2 % Slippage)",
              adverse: "Ungünstige Ausführung",
              none: "Vor Kosten",
            }}
            onChange={setCost}
          />
        </div>
        <p className="sr-muted">
          Ändert nur diese Rechnung. Signal und Entscheidung bleiben, wie sie
          gespeichert sind.
        </p>
      </Card>
      <Kept<Scenario> polled={polled} what="Szenario">
        {(data) => (
          <>
            <Card title="Erwartung aus früheren Fällen" kind="before">
              <p className="si-big" data-testid="si-scenario-net">
                {data.computable ? (
                  <Amount value={data.net} />
                ) : (
                  <b>Nicht berechenbar</b>
                )}
                <small>netto je Position</small>
              </p>
              {data.computable ? (
                <>
                  <Row label="Brutto">
                    <Amount value={data.gross} />
                  </Row>
                  <Row label="Kosten">{sol(data.costs, 4)} SOL</Row>
                  <Row label="davon Preiswirkung">
                    {sol(data.impact, 4)} SOL
                  </Row>
                  <Row label="Wirkung der Verzögerung gegenüber 5 s">
                    {data.delay_effect === null
                      ? "nicht berechenbar"
                      : `${signed(data.delay_effect, 4)} SOL`}
                  </Row>
                  <Row label="Unsicherheit (90 %)">
                    {data.low === null
                      ? "nicht berechenbar"
                      : `${signed(data.low, 4)} bis ${signed(data.high, 4)} SOL`}
                  </Row>
                  <Row label="Ungeklärte als Totalverlust gerechnet">
                    <Amount value={data.conservative} />
                  </Row>
                </>
              ) : (
                <p className="sr-muted">
                  {data.reason ?? "Zu wenige belegte Vergleichsfälle."}
                </p>
              )}
              <Row label="Belegte Vergleichsfälle">
                {data.cases} in {data.tokens} Token
              </Row>
              <Row label="Vergleichsgruppe">{scopeText(data.scope)}</Row>
              <Row label="Ausstieg ungeklärt / kein Einstieg">
                {data.unresolved} / {data.no_entry}
              </Row>
              <p className="sr-muted">
                Grundlage: {data.basis}. Kosten und Slippage sind
                Modellannahmen, Kurse sind aufgezeichnet.
              </p>
            </Card>
            <Card title="Dieses Signal unter denselben Annahmen" kind="after">
              {data.own.parts ? (
                <>
                  <Row label="Netto">
                    <Amount value={data.own.parts.net} />
                  </Row>
                  <Row label="Haltedauer">{span(data.own.hold)}</Row>
                </>
              ) : (
                <Row label="Ergebnis">{settledText(data.own)}</Row>
              )}
            </Card>
          </>
        )}
      </Kept>
    </>
  );
}

const VERDICT: Record<string, [string, string]> = {
  SUPPORTS: ["spricht dafür", "ok"],
  OBJECTS: ["spricht dagegen", "bad"],
  OPEN: ["offen", "open"],
  NEUTRAL: ["ohne Urteil", "none"],
  RECORDED: ["aufgezeichnet", "none"],
  NOT_INVOLVED: ["nicht beteiligt", "none"],
};
const INFLUENCE: Record<string, string> = {
  BLOCKS: "verhindert ein Signal",
  ALLOWS: "steht einem Signal nicht im Weg",
  DECIDES: "trifft die Entscheidung",
  NONE: "kein direkter Einfluss",
};
const DONE: Record<string, string> = {
  DONE: "bearbeitet",
  NOT_INVOLVED: "nicht beteiligt",
};

function Agents({ detail }: { detail: Detail }) {
  if (!detail.decision)
    return <div className="sr-empty">Noch keine Entscheidung gespeichert.</div>;
  return (
    <>
      <p className="sr-muted">
        Feste Regeln, kein Sprachmodell. Gespeichert mit der Entscheidung vom{" "}
        {stamp(detail.decision.decided_at)}, kein Live-Status.
      </p>
      <ul className="si-agents">
        {detail.decision.agents.map((agent) => {
          const [text, kind] = VERDICT[agent.verdict] ?? [
            agent.verdict,
            "open",
          ];
          return (
            <li
              key={agent.agent}
              className="sr-box"
              data-idle={agent.verdict === "NOT_INVOLVED" ? "" : undefined}
            >
              <header>
                <h2>{agent.agent}</h2>
                <span className="si-badge" data-kind={kind}>
                  {text}
                </span>
              </header>
              <small>{agent.task}</small>
              <p>{agent.reason}</p>
              <Row label="Status">{DONE[agent.status] ?? agent.status}</Row>
              <Row label="Einfluss">
                {INFLUENCE[agent.influence] ?? agent.influence}
              </Row>
              <Row label="Zeitpunkt">{stamp(agent.at)}</Row>
              {agent.evidence.length > 0 ? (
                <Row label="Belege">{agent.evidence.join(" · ")}</Row>
              ) : null}
              {agent.missing.length > 0 ? (
                <Row label="Fehlt">{agent.missing.join(", ")}</Row>
              ) : null}
            </li>
          );
        })}
      </ul>
    </>
  );
}
