"use client";
import {
  label,
  num,
  percent,
  when,
  withRun,
  type ApprovalView,
  type BudgetReport,
  type GuardView,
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

const GUARD_LABELS: Record<string, string> = {
  max_rpc_requests: "RPC-Anfragen",
  max_http_attempts: "HTTP-Versuche",
  max_rpc_per_minute: "RPC-Anfragen pro Minute",
  max_retries: "Wiederholungen",
  max_concurrency: "Gleichzeitige Anfragen",
  max_ws_messages: "Stream-Nachrichten",
  max_ws_bytes: "Stream-Bytes",
  max_reconnects: "Reconnects",
  max_ws_messages_per_minute: "Stream-Nachrichten pro Minute",
  max_duration_seconds: "Laufzeit in Sekunden",
};

function periodText(period: string, start: string) {
  const [year, month, day] = start.split("-");
  if (period === "DAY" && day) return `Tag ${day}.${month}.${year}`;
  if (period === "MONTH" && month) return `Monat ${month}/${year}`;
  return `${period} ${start}`;
}

function provider(name: string) {
  if (name === "HELIUS_FREE") return "Helius (Anreicherung)";
  if (name === "PUMPPORTAL_FREE") return "PumpPortal (Entdeckung)";
  return name;
}

// System & Budget: approval limits, technical guards, usage, reservations and
// billing — kept apart, each with its own source.
export function SystemArea() {
  const { run } = useCockpit();
  const report = useRead<BudgetReport>(withRun("budget", run));
  return (
    <Read polled={report} what="System und Budget">
      {(data) => (
        <>
          <SelectionNote selection={data.selection} />
          {data.runs.length === 0 ? (
            <Empty>Für diese Auswahl ist kein Lauf gespeichert.</Empty>
          ) : (
            data.runs.map((item) => (
              <RunBudget
                key={item.run.run_id}
                label={item.run.label}
                started={item.run.started_at}
                approval={item.approval}
                guards={item.technical_guards}
                runGuards={item.run_guards}
              />
            ))
          )}
          <div className="ck-cols">
            <Panel title="Gemeinsame Perioden (Tag und Monat)" id="periods">
              <p className="ck-note">
                Tages- und Monatszeilen enthalten alle Läufe dieser Periode, nie
                einen einzelnen Lauf.
              </p>
              <Table
                caption="Gemeinsame Budgetperioden"
                head={[
                  { text: "Provider" },
                  { text: "Periode" },
                  { text: "Credits reserviert", numeric: true },
                  { text: "Grenze", numeric: true },
                  { text: "Anteil", numeric: true },
                ]}
              >
                {data.shared_periods.map((row) => (
                  <tr key={`${row.provider}-${row.period}-${row.period_start}`}>
                    <td>{provider(row.provider)}</td>
                    <td>{periodText(row.period, row.period_start)}</td>
                    <td className="ck-num">{num(row.credits_used)}</td>
                    <td className="ck-num">{num(row.credits_limit)}</td>
                    <td className="ck-num">
                      {row.credits_limit
                        ? percent(row.credits_used, row.credits_limit)
                        : "–"}
                    </td>
                  </tr>
                ))}
              </Table>
            </Panel>
            <Panel title="Provider und Kostenmodell" id="plan">
              <Facts
                items={[
                  ["Provider-Plan", "Helius Free"],
                  [
                    "Monatliche Credits",
                    num(data.provider_plan.monthly_credits),
                  ],
                  [
                    "Anfragen pro Sekunde",
                    num(data.provider_plan.requests_per_second),
                  ],
                  [
                    "Quelle",
                    "Provider-Dokumentation, nicht vom Provider abgefragt",
                  ],
                ]}
              />
              <Table
                caption="Reservierungsmodell je Methode"
                head={[
                  { text: "Methode" },
                  { text: "Reserviert", numeric: true },
                  { text: "Erwartet", numeric: true },
                  { text: "Grundlage" },
                ]}
              >
                {data.reservation_model.map((row) => (
                  <tr key={row.method}>
                    <td className="ck-mono">{row.method}</td>
                    <td className="ck-num">{num(row.reserved)}</td>
                    <td className="ck-num">{num(row.expected)}</td>
                    <td>{label(row.expected_basis)}</td>
                  </tr>
                ))}
              </Table>
              <p className="ck-note">
                getTransaction bleibt mit{" "}
                {num(data.reservation_decision.getTransaction_reserved)} Credits
                reserviert: Die Dokumentation nennt 1 und 10; zwei
                Dashboard-Abgleiche (LIVE02: 2 Aufrufe, LIVE03: 1 Aufruf) passen
                zu 1 Credit, sind aber kein allgemeines Preismodell.
              </p>
            </Panel>
          </div>
        </>
      )}
    </Read>
  );
}

function RunBudget({
  label: runLabel,
  started,
  approval,
  guards,
  runGuards,
}: {
  label: string;
  started: string;
  approval: ApprovalView[];
  guards: GuardView[];
  runGuards: Record<string, unknown> | null;
}) {
  const helius = approval.find((row) => row.provider === "HELIUS_FREE");
  return (
    <>
      <Panel title={`Approval ${runLabel}`} id={`approval-${runLabel}`}>
        <p className="ck-lede">
          Genehmigtes Budget dieses Laufs (Start {when(started)}). Das ist die
          verbindliche Grenze; technische Schutzgrenzen liegen darüber und sind
          nur Absicherung.
        </p>
        {helius ? (
          <Figures>
            <Figure
              value={`${num(helius.usage.credits_reserved)} / ${num(helius.credits_limit)}`}
              label="Credits reserviert / genehmigt"
              evidence="measured"
              hint={
                helius.credits_limit
                  ? percent(helius.usage.credits_reserved, helius.credits_limit)
                  : undefined
              }
            />
            <Figure
              value={`${num(helius.usage.http_attempts)} / ${num(helius.requests_limit)}`}
              label="Versuche / genehmigt"
              evidence="measured"
              hint={`${num(helius.usage.requests)} Anfragen beantwortet laut Ledger`}
            />
            <Figure
              value={
                helius.credits.expected === null
                  ? "unbekannt"
                  : num(helius.credits.expected)
              }
              label="Credits erwartet"
              evidence={
                helius.credits.expected === null ? "missing" : "derived"
              }
              hint="Kostenmodell je Methode"
            />
            <Figure
              value={
                helius.credits.billed === null
                  ? "nicht bestätigt"
                  : num(helius.credits.billed)
              }
              label="Credits abgerechnet"
              evidence={helius.credits.billed === null ? "missing" : "measured"}
              hint={
                helius.credits.billed === null
                  ? "kein Provider-Nachweis"
                  : `Dashboard ${num(helius.credits.dashboard_before)} → ${num(helius.credits.dashboard_after)}`
              }
            />
          </Figures>
        ) : (
          <Empty>
            Für diesen Lauf ist keine Helius-Approval-Zeile gespeichert.
          </Empty>
        )}
        <Table
          caption="Approval-Grenzen und Verbrauch je Provider"
          head={[
            { text: "Provider" },
            { text: "Credits", numeric: true },
            { text: "Anfragen", numeric: true },
            { text: "Stream-Nachrichten", numeric: true },
            { text: "Reconnects", numeric: true },
            { text: "Erschöpft" },
          ]}
        >
          {approval.map((row) => (
            <tr key={row.provider}>
              <td>{provider(row.provider)}</td>
              <td className="ck-num">
                {num(row.usage.credits_reserved)} / {num(row.credits_limit)}
              </td>
              <td className="ck-num">
                {num(row.usage.requests)} / {num(row.requests_limit)}
              </td>
              <td className="ck-num">
                {num(row.usage.ws_messages)} / {num(row.ws_messages_limit)}
              </td>
              <td className="ck-num">
                {num(row.usage.reconnects)} / {num(row.reconnects_limit)}
              </td>
              <td>
                {row.usage.exhausted ? (
                  <Tag evidence="missing">{row.usage.exhausted}</Tag>
                ) : (
                  "nein"
                )}
              </td>
            </tr>
          ))}
        </Table>
        {helius ? (
          <Details summary="Anfragen je Methode und Abrechnungsnachweis">
            <Table
              caption="Anfragen je Methode"
              head={[{ text: "Methode" }, { text: "Versuche", numeric: true }]}
            >
              {Object.entries(helius.usage.by_method).map(([method, count]) => (
                <tr key={method}>
                  <td className="ck-mono">{method}</td>
                  <td className="ck-num">{num(count)}</td>
                </tr>
              ))}
            </Table>
            <Facts
              items={[
                [
                  "Reserviert",
                  `${num(helius.credits.reserved)} (${label(helius.credits.reserved_basis)})`,
                ],
                [
                  "Erwartet",
                  `${num(helius.credits.expected)} (${label(helius.credits.expected_basis)})`,
                ],
                [
                  "Abgerechnet",
                  helius.credits.billed === null
                    ? "nicht vom Provider bestätigt"
                    : `${num(helius.credits.billed)} (${label(helius.credits.billed_basis)})`,
                ],
                [
                  "Quelle",
                  helius.credits.billed_source
                    ? "Helius-Dashboard, vom Betreiber vor und nach dem Lauf abgelesen"
                    : "keine",
                ],
              ]}
            />
          </Details>
        ) : null}
      </Panel>
      <Panel
        title={`Technische Schutzgrenzen ${runLabel}`}
        id={`guards-${runLabel}`}
      >
        <p className="ck-note">
          Schutzgrenzen des Observers im Speicher. Sie greifen nur, falls die
          Approval-Prüfung versagt, und sind nicht das genehmigte Budget.
        </p>
        {guards.length === 0 ? (
          <Empty>Für diesen Lauf sind keine Schutzgrenzen gespeichert.</Empty>
        ) : (
          <div className="ck-cols">
            {guards.map((guard) => (
              <div key={guard.guard}>
                <h3>
                  {guard.applies_to.startsWith("HELIUS")
                    ? "Helius (Anreicherung)"
                    : "PumpPortal (Entdeckung)"}
                </h3>
                <Table
                  caption={`Schutzgrenzen ${guard.guard}`}
                  head={[{ text: "Grenze" }, { text: "Wert", numeric: true }]}
                >
                  {Object.entries(guard.limits).map(([name, value]) => (
                    <tr key={name}>
                      <td>{GUARD_LABELS[name] ?? name}</td>
                      <td className="ck-num">{num(value)}</td>
                    </tr>
                  ))}
                </Table>
              </div>
            ))}
          </div>
        )}
        {runGuards ? (
          <Details summary="Laufbezogene Schutzmechanismen">
            <Facts
              items={[
                ["Genau ein Lauf", runGuards.single_run ? "ja" : "nein"],
                [
                  "Versuche pro Sekunde",
                  num(runGuards.helius_attempts_per_second as number),
                ],
                [
                  "Credit-Fenster",
                  runGuards.helius_credit_rate
                    ? `${num((runGuards.helius_credit_rate as { credits: number }).credits)} Credits je ${num((runGuards.helius_credit_rate as { seconds: number }).seconds)} s`
                    : "unbekannt",
                ],
                [
                  "Erlaubte Methoden",
                  Array.isArray(runGuards.allowed_methods)
                    ? (runGuards.allowed_methods as string[]).join(", ")
                    : "unbekannt",
                ],
                [
                  "Stopp bei erschöpftem Helius-Budget",
                  runGuards.stop_on_helius_exhausted ? "ja" : "nein",
                ],
              ]}
            />
          </Details>
        ) : null}
      </Panel>
    </>
  );
}
