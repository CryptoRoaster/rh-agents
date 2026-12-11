"use client";
import { useState } from "react";
import {
  label,
  levelEvidence,
  num,
  ruleText,
  signalTitle,
  when,
  withRun,
  type RugReport,
  type Signal,
  type SignalLevel,
  plain,
} from "@/lib/cockpit";
import { useCockpit, useRead } from "../shell";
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

const PAGE = 25;

function signalValue(signal: Signal): string {
  const value = signal.value;
  if (signal.code === "PRICE_DROP_OBSERVED" || signal.code.endsWith("_SHARE"))
    return `${Math.round(Number(value) * 1000) / 10} %`;
  if (
    signal.code === "LARGE_CREATOR_INITIAL_BUY" ||
    signal.code === "HOLDER_CONCENTRATION"
  )
    return `${Math.round(Number(value) * 1000) / 10} % des Angebots`;
  if (signal.code === "SERIAL_CREATOR") return `${num(Number(value))} Launches`;
  if (signal.code === "SHARED_FUNDING_SOURCE")
    return `${num(Number(value))} gemeinsame Quelle(n)`;
  if (Array.isArray(value)) return value.map((v) => plain(v, 32)).join(", ");
  if (typeof value === "string" && /^[A-Z][A-Z_]+$/.test(value))
    return label(value);
  return plain(value, 48);
}

function basisText(basis: string): string {
  if (basis === "MEASURED") return "On-Chain gelesen";
  if (basis === "PROVIDER_STATED") return "Provider-Angabe";
  if (basis === "DERIVED") return "Abgeleitet";
  return basis;
}

// Rug Intelligence V1: explainable signals, each with origin and limit.
export function RugArea() {
  const { run } = useCockpit();
  const [level, setLevel] = useState<SignalLevel | "">("");
  const [offset, setOffset] = useState(0);
  const query = new URLSearchParams({
    limit: String(PAGE),
    offset: String(offset),
  });
  if (level) query.set("level", level);
  const report = useRead<RugReport>(withRun(`rug?${query}`, run));
  return (
    <Read polled={report} what="Rug Intelligence">
      {(data) => (
        <>
          <SelectionNote selection={data.selection} />
          <div className="ck-banner" data-tone="warn" role="note">
            <strong>Hinweise, keine Urteile.</strong>
            Jedes Signal ist eine Beobachtung mit Herkunft und Aussagegrenze –
            keine Rug-Pull-Klassifizierung und keine Wahrscheinlichkeit.
            Mayhem-Modus, fehlende Daten und Provider-Fehler sind für sich kein
            Betrugsnachweis.
          </div>
          <Panel title="Signale im Lauf" id="rug-summary">
            <Figures>
              <Figure
                value={num(data.summary.launches_review)}
                label="Launches zur Prüfung"
                evidence="derived"
                hint="mindestens ein Prüfhinweis"
              />
              <Figure
                value={num(data.summary.launches_watch_only)}
                label="Nur zu beobachten"
                evidence="derived"
              />
              <Figure
                value={num(data.summary.launches_without_signal)}
                label="Ohne Signal"
                evidence="context"
                hint="nicht unbedenklich, nur ohne Befund"
              />
              <Figure
                value={`${num(data.coverage.holders_read)} / ${num(data.coverage.launches)}`}
                label="Halter gelesen"
                evidence={data.coverage.holders_read ? "measured" : "missing"}
                hint="Ohne Lesung bleibt Konzentration unbekannt"
              />
            </Figures>
            <WalletCoverage data={data} />
          </Panel>

          <Panel
            title="Launches mit Signalen"
            id="rug-launches"
            aside={
              <label className="ck-field">
                Stufe
                <select
                  value={level}
                  onChange={(event) => {
                    setOffset(0);
                    setLevel(event.target.value as SignalLevel | "");
                  }}
                >
                  <option value="">Prüfen und Beobachten</option>
                  <option value="REVIEW">Nur Prüfen</option>
                  <option value="WATCH">Nur Beobachten</option>
                  <option value="CONTEXT">
                    Alle mit Signal, inkl. Kontext
                  </option>
                </select>
              </label>
            }
          >
            {data.launches.items.length === 0 ? (
              <Empty>
                Für diese Stufe gibt es im gewählten Lauf keine Launches mit
                Signal.
              </Empty>
            ) : (
              <ul className="ck-signal-list">
                {data.launches.items.map((item) => (
                  <li
                    key={item.launch_id}
                    className="ck-signal"
                    data-evidence={
                      item.review
                        ? "missing"
                        : item.watch
                          ? "pending"
                          : "context"
                    }
                  >
                    <header>
                      <strong>{plain(item.symbol ?? item.mint, 32)}</strong>
                      <span className="ck-note ck-mono">
                        {plain(item.mint, 44)}
                      </span>
                      <span className="ck-note">
                        erkannt {when(item.discovered_at)}
                      </span>
                    </header>
                    <ul className="ck-signal-list">
                      {item.signals.map((signal, index) => (
                        <li key={`${signal.code}-${index}`}>
                          <Tag evidence={levelEvidence(signal.level)}>
                            {label(signal.level)}
                          </Tag>{" "}
                          <strong>{signalTitle(signal.code)}</strong>:{" "}
                          {signalValue(signal)}{" "}
                          <span className="ck-note">
                            ({basisText(signal.basis)}, Quelle{" "}
                            {String(signal.evidence.source ?? "unbekannt")})
                          </span>
                          <div className="ck-signal-limit">
                            Aussagegrenze:{" "}
                            {ruleText(signal.code, "limit", signal.limit)}
                          </div>
                        </li>
                      ))}
                    </ul>
                  </li>
                ))}
              </ul>
            )}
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
                {data.launches.total === 0
                  ? "0"
                  : `${num(offset + 1)}–${num(Math.min(offset + PAGE, data.launches.total))}`}{" "}
                von {num(data.launches.total)}
              </span>
              <button
                type="button"
                className="ck-button"
                disabled={offset + PAGE >= data.launches.total}
                onClick={() => setOffset(offset + PAGE)}
              >
                Weiter
              </button>
            </div>
          </Panel>

          <Panel
            title="Abgelehnte und abweichende Provider-Meldungen"
            id="rug-stream"
          >
            <p className="ck-note">
              Diese Meldungen wurden nicht als Launch gespeichert. Sie
              beschreiben den Datenstrom, nicht das Verhalten eines Tokens.
            </p>
            <Table
              caption="Stream-Signale des Laufs"
              head={[
                { text: "Signal" },
                { text: "Stufe" },
                { text: "Anzahl", numeric: true },
                { text: "Proben", numeric: true },
                { text: "Aussagegrenze" },
              ]}
            >
              {data.stream.map((item) => (
                <tr key={item.code}>
                  <td>{signalTitle(item.code)}</td>
                  <td>
                    <Tag evidence={levelEvidence(item.level)}>
                      {label(item.level)}
                    </Tag>
                  </td>
                  <td className="ck-num">{num(item.count)}</td>
                  <td className="ck-num">{num(item.samples_kept)}</td>
                  <td>{ruleText(item.code, "limit", item.limit)}</td>
                </tr>
              ))}
            </Table>
            <Details summary="Gespeicherte Proben (begrenzt, je Klasse höchstens 10)">
              {data.stream.every((item) => item.samples.length === 0) ? (
                <Empty>Keine Proben gespeichert.</Empty>
              ) : (
                <Table
                  caption="Proben abgelehnter Meldungen"
                  head={[
                    { text: "Signal" },
                    { text: "Empfangen" },
                    { text: "Symbol" },
                    { text: "Mint" },
                    { text: "Ursache" },
                  ]}
                >
                  {data.stream.flatMap((item) =>
                    item.samples.map((sample, index) => (
                      <tr key={`${item.code}-${index}`}>
                        <td>{signalTitle(item.code)}</td>
                        <td>{when(sample.received_at)}</td>
                        <td>{plain(sample.symbol, 24)}</td>
                        <td className="ck-mono">{plain(sample.mint, 44)}</td>
                        <td>
                          {sample.cause === "UNDETERMINED"
                            ? "nicht bestimmt"
                            : plain(sample.cause, 32)}
                        </td>
                      </tr>
                    )),
                  )}
                </Table>
              )}
              {data.stream
                .filter((item) => item.by_finding)
                .map((item) => (
                  <Facts
                    key={item.code}
                    items={Object.entries(item.by_finding ?? {}).flatMap(
                      ([finding, subjects]) =>
                        Object.entries(subjects).map(
                          ([subject, count]) =>
                            [`${finding}: ${subject}`, num(count)] as [
                              string,
                              string,
                            ],
                        ),
                    )}
                  />
                ))}
            </Details>
          </Panel>

          <Panel title="Signalkatalog (Regeln V1)" id="rug-catalog">
            <p className="ck-note">
              Regelversion {data.rules_version}. Schwellen sind feste Parameter,
              keine gelernten Gewichte.
            </p>
            <Table
              caption="Regeln der Rug Intelligence"
              head={[
                { text: "Signal" },
                { text: "Grundlage" },
                { text: "Herkunft" },
                { text: "Stufen" },
                { text: "Aussagegrenze" },
              ]}
            >
              {data.catalog.map((rule) => (
                <tr key={rule.code}>
                  <td>
                    <strong>{signalTitle(rule.code)}</strong>
                    <div className="ck-note">
                      {rule.scope === "LAUNCH" ? "je Launch" : "Datenstrom"}
                    </div>
                  </td>
                  <td>{basisText(rule.basis)}</td>
                  <td>{ruleText(rule.code, "origin", rule.origin)}</td>
                  <td>{ruleText(rule.code, "levels", rule.levels)}</td>
                  <td>{ruleText(rule.code, "limit", rule.limit)}</td>
                </tr>
              ))}
            </Table>
          </Panel>
        </>
      )}
    </Read>
  );
}

function WalletCoverage({ data }: { data: RugReport }) {
  const wallet = data.coverage.wallet_funding;
  if (!wallet.available)
    return (
      <p className="ck-note">
        Funding-Signale nicht verfügbar: Wallet-Datenbank ist nicht angebunden.
        Finanzierungsbeziehungen bleiben unbekannt.
      </p>
    );
  return (
    <p className="ck-note">
      Funding-Abdeckung: {num(wallet.creators)} Ersteller im Lauf,{" "}
      {num(wallet.known_to_wallet_memory)} in der Wallet-Datenbank bekannt,{" "}
      {num(wallet.history_analysed)} mit analysierter Historie. Für{" "}
      {num(wallet.unknown)} Ersteller ist die Finanzierung unbekannt – nicht
      „unabhängig“.
    </p>
  );
}
