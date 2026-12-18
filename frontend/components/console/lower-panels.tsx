"use client";
import {
  ShieldCheck,
  SlidersHorizontal,
  LockKeyhole,
  Power,
  TrendingUp,
} from "lucide-react";
import { clock, num } from "@/lib/cockpit";
import {
  allPositions,
  counts,
  ratio,
  shortMint,
  sol,
  word,
} from "@/lib/paper-trading";
import { operationsProblem, useOperations, usePilotView } from "./operations";
import { PanelHeading, StatusBadge } from "./ui";
// The chosen pilot's market observation: its candidate pool, the curves it
// followed and why the others were left (recorded selection, never a score).
export function MarketAnalytics() {
  const ops = useOperations();
  const view = usePilotView();
  const problem = operationsProblem(ops);
  const activity = view?.activity;
  const candidates = activity?.candidates;
  const refusals = counts(candidates?.last_refusal_per_curve).slice(0, 4);
  return (
    <section
      className="panel analytics-panel"
      id="analytics"
      data-source="pilot"
    >
      <PanelHeading title="Marktbeobachtung">
        <span className="subtle-label">
          {view ? `PILOT${String(view.number).padStart(2, "0")}` : "–"}
          {view?.live ? " · vorläufig" : ""}
        </span>
      </PanelHeading>
      {problem || !activity ? (
        <p className="solana-panel-state" role="status">
          {problem ?? "Keine Laufzahlen für diesen Pilot."}
        </p>
      ) : (
        <div className="analytics-metrics">
          <div>
            <h3>Kandidaten im Pool</h3>
            <strong>{num(activity.selection?.pool ?? 0)}</strong>
            <small>
              {num(candidates?.screened_curves ?? 0)} Kurven geprüft ·{" "}
              {num(activity.selection?.screens ?? 0)} Prüfungen
            </small>
          </div>
          <div>
            <h3>Verfolgte Kurven</h3>
            <strong>{num(activity.follows.length)}</strong>
            <small>
              {num(activity.eligible_instants ?? 0)} zulässige
              Entscheidungszeitpunkte
            </small>
          </div>
          <div>
            <h3>Häufigste Ablehnung</h3>
            <ul className="plain-list">
              {refusals.length ? (
                refusals.map(([code, n]) => (
                  <li key={code}>
                    {word(code)} <b>{num(n)}</b>
                  </li>
                ))
              ) : (
                <li>keine aufgezeichnet</li>
              )}
            </ul>
          </div>
          <div>
            <h3>Gewählte Kandidaten</h3>
            <ul className="plain-list">
              {activity.chosen.length ? (
                activity.chosen.slice(0, 4).map((c) => (
                  <li key={c.mint ?? ""} title={c.mint ?? undefined}>
                    {shortMint(c.mint)} {sol(c.real_sol_lamports)} ·{" "}
                    {word(c.state)}
                  </li>
                ))
              ) : (
                <li>keine Kurve gewählt</li>
              )}
            </ul>
          </div>
        </div>
      )}
    </section>
  );
}
// The chosen pilot's resources against its hard per-run limits.
export function RiskDistribution() {
  const ops = useOperations();
  const view = usePilotView();
  const problem = operationsProblem(ops);
  const resources = view?.activity?.resources;
  const rows: [
    string,
    { used: number | null; limit: number | null } | undefined,
  ][] = [
    ["Reservierte Credits", resources?.reserved_credits],
    ["HTTP-Abfragen", resources?.http_reads],
    ["Stream-Nachrichten", resources?.messages],
    ["Stream-Bytes", resources?.bytes],
    ["Abonnements", resources?.subscriptions],
  ];
  return (
    <section className="panel risk-panel" id="resources" data-source="pilot">
      <PanelHeading title="Ressourcen je Lauf">
        <span className="subtle-label">harte Grenzen des Piloten</span>
      </PanelHeading>
      {problem || !resources ? (
        <p className="solana-panel-state" role="status">
          {problem ?? "Keine Ressourcenzahlen für diesen Pilot."}
        </p>
      ) : (
        <div className="resource-rows">
          {rows.map(([label, pair]) => {
            const used = pair?.used ?? null;
            const limit = pair?.limit ?? null;
            const width =
              used != null && limit ? Math.min(100, (used / limit) * 100) : 0;
            return (
              <div key={label} className="resource-row">
                <span>{label}</span>
                <div className="meter" aria-hidden="true">
                  <i style={{ width: `${width}%` }} />
                </div>
                <strong>
                  {used != null ? num(used) : "nicht erfasst"} /{" "}
                  {limit != null ? num(limit) : "–"}
                </strong>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
function Net({ lamports }: { lamports: number | null | undefined }) {
  if (lamports == null) return <span>nicht belegt</span>;
  return (
    <span className={lamports < 0 ? "negative" : "positive"}>
      {sol(lamports, { sign: true })}
    </span>
  );
}
// Virtual buys and sells of the chosen pilot's three books, newest first.
export function RecentTrades() {
  const ops = useOperations();
  const view = usePilotView();
  const problem = operationsProblem(ops);
  const rows = allPositions(view?.books ?? [])
    .flatMap((p) => [
      { at: p.entry.fill_at, side: "KAUF", p },
      ...(p.exit ? [{ at: p.exit.fill_at, side: "VERKAUF", p }] : []),
    ])
    .filter((row) => row.at)
    .sort((a, b) => String(b.at).localeCompare(String(a.at)));
  return (
    <section className="panel table-panel" id="trades" data-source="pilot">
      <PanelHeading title="Letzte Paper-Trades">
        <span className="subtle-label">
          virtuell · kein Fill auf einer Chain
        </span>
      </PanelHeading>
      {problem ? (
        <p className="solana-panel-state" role="status">
          {problem}
        </p>
      ) : rows.length ? (
        <div
          className="table-scroll"
          tabIndex={0}
          role="region"
          aria-label="Letzte Paper-Trades"
        >
          <table>
            <thead>
              <tr>
                {["Zeit", "Buch", "Token", "Seite", "Größe", "Netto"].map(
                  (x) => (
                    <th key={x}>{x}</th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {rows.map(({ at, side, p }) => (
                <tr key={`${p.rule}-${p.follow}-${side}`}>
                  <td>{clock(at)}</td>
                  <td>{p.rule}</td>
                  <td>
                    <strong title={p.mint ?? undefined}>
                      {shortMint(p.mint)}
                    </strong>
                  </td>
                  <td>
                    <StatusBadge tone={side === "KAUF" ? "green" : "red"}>
                      {side}
                    </StatusBadge>
                  </td>
                  <td>{sol(p.entry.lamports_in)}</td>
                  <td>
                    {side === "VERKAUF" ? (
                      <Net lamports={p.result?.pnl_after_all_costs_lamports} />
                    ) : (
                      "–"
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="solana-panel-state" role="status">
          Kein virtueller Trade in diesem Pilot.
        </p>
      )}
      <div className="table-caption">
        Netto nach Kurvengebühren, Preisimpact, Abschlag, Netzwerk und Rent
      </div>
    </section>
  );
}
// Positions without an evidenced exit: open while the run lasts, unresolved
// after it. Their value is never estimated.
export function OpenPositions() {
  const ops = useOperations();
  const view = usePilotView();
  const problem = operationsProblem(ops);
  const rows = allPositions(view?.books ?? []).filter(
    (p) => p.status !== "CLOSED",
  );
  return (
    <section className="panel table-panel" id="positions" data-source="pilot">
      <PanelHeading title="Offene und ungelöste Positionen">
        <span className="subtle-label">ohne belegten Exit kein Wert</span>
      </PanelHeading>
      {problem ? (
        <p className="solana-panel-state" role="status">
          {problem}
        </p>
      ) : rows.length ? (
        <div
          className="table-scroll"
          tabIndex={0}
          role="region"
          aria-label="Offene und ungelöste Positionen"
        >
          <table>
            <thead>
              <tr>
                {["Token", "Buch", "Status", "Einstieg", "Größe", "Wert"].map(
                  (x) => (
                    <th key={x}>{x}</th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {rows.map((p) => (
                <tr key={`${p.rule}-${p.follow}`}>
                  <td>
                    <strong title={p.mint ?? undefined}>
                      {shortMint(p.mint)}
                    </strong>
                  </td>
                  <td>{p.rule}</td>
                  <td>
                    <StatusBadge tone={p.status === "OPEN" ? "orange" : "red"}>
                      {p.status === "OPEN" ? "OFFEN" : "UNGELÖST"}
                    </StatusBadge>
                  </td>
                  <td>{clock(p.entry.fill_at)}</td>
                  <td>{sol(p.entry.lamports_in)}</td>
                  <td>nicht belegt</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="solana-panel-state" role="status">
          Keine offene oder ungelöste Position.
        </p>
      )}
      <div className="table-caption">
        {view?.live ? "Offen: Lauf läuft, Exit ausstehend · " : ""}Ungelöst:
        kein bewiesener Exit-Zustand
      </div>
    </section>
  );
}
// The chosen pilot's paper terms (virtual capital, entry, exits) and the
// per-run hard limits; read only, nothing here changes them.
export function GlobalControls() {
  const view = usePilotView();
  const terms = view?.terms;
  const limit = view?.activity?.resources.reserved_credits.limit;
  return (
    <section className="panel controls-panel">
      <PanelHeading title="Globale Steuerung">
        <span className="subtle-label">Nur lesend</span>
        <SlidersHorizontal size={14} />
      </PanelHeading>
      <div className="control-rows">
        <div className="kill-row">
          <span>
            <Power size={13} />
            Kill Switch
          </span>
          <button
            disabled
            className="switch"
            aria-label="Kill-Switch nicht verfügbar: lesende Policy-Vorschau"
          />
        </div>
        {[
          [
            "Virtuelles Kapital je Buch",
            terms ? sol(terms.virtual_capital_lamports) : "–",
          ],
          ["Einstieg je Position", terms ? sol(terms.entry_lamports) : "–"],
          [
            "Gewinnziel / Verlustgrenze",
            terms
              ? `${ratio(terms.take_profit, { sign: true })} / ${ratio(terms.stop_loss)}`
              : "–",
          ],
          ["Credits je Lauf", limit != null ? num(limit) : "–"],
        ].map(([label, value]) => (
          <div key={label}>
            <span>
              <ShieldCheck size={12} />
              {label}
            </span>
            <strong>{value}</strong>
          </div>
        ))}
      </div>
      <div className="execution-boundary">
        <div>
          Live-Ausführung<strong>DEAKTIVIERT</strong>
        </div>
        <div>
          <span>
            <LockKeyhole size={11} /> Wallet / Signer
          </span>
          <strong>NICHT KONFIGURIERT</strong>
        </div>
      </div>
      <p className="control-caption">
        <TrendingUp size={11} /> Lesende Paper-Policy-Vorschau
      </p>
    </section>
  );
}
