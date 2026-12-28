"use client";
import { num, when } from "@/lib/cockpit";
import {
  code,
  FILTER_TEXT,
  researchPath,
  share,
  signed,
  sol,
  type Methodology,
  type Patterns,
  type StrategyId,
  type Validation,
  type VerdictItem,
} from "@/lib/strategy";
import { useRead } from "../shell";
import type { Navigation } from "./area";
import { Box, intervalText, Kept, Letter, Metric, Money, Track } from "./parts";

// --- patterns ----------------------------------------------------------------------------------

export function PatternsView({ nav }: { nav: Navigation }) {
  const found = useRead<Patterns>(researchPath("patterns", nav.filters));
  return (
    <Kept polled={found} what="Marktmuster">
      {(data) => (
        <>
          <p className="sr-muted">
            Feste Regeln auf Merkmalen vor dem Einstieg. Jedes Auslösen zählt,
            auch wenn der Kurs danach fiel.
          </p>
          {data.patterns.map((p) => (
            <Box
              key={p.code}
              title={`${p.code} · ${p.name}`}
              aside={<span className="sr-badge">{code(p.status)}</span>}
            >
              <p>{p.rule}.</p>
              {p.figures ? (
                <>
                  <div className="sr-stats">
                    <span className="sr-stat">
                      <small>Häufigkeit</small>
                      <b>{num(p.signals)}</b>
                    </span>
                    <span className="sr-stat">
                      <small>Gewertet</small>
                      <b>{num(p.figures.positions)}</b>
                    </span>
                    <span className="sr-stat">
                      <small>Netto SOL</small>
                      <Money value={p.figures.net} />
                    </span>
                    <span className="sr-stat">
                      <small>Treffer</small>
                      <b>{share(p.figures.hit_rate)}</b>
                    </span>
                  </div>
                  <Metric
                    label="90-%-Intervall je Position"
                    value={intervalText(p.figures.interval)}
                  />
                  <Metric
                    label="Vorsprung vor Zufall"
                    value={intervalText(p.against_random)}
                  />
                  <Metric
                    label="Vorsprung vor Momentum"
                    value={intervalText(p.against_momentum)}
                  />
                  <Metric
                    label="Außerhalb der Entwicklung"
                    value={
                      p.forward?.positions
                        ? `${num(p.forward.positions)} Positionen, ${signed(p.forward.net)} SOL`
                        : `noch keine Position (${num(p.forward?.signals)} Signale)`
                    }
                  />
                  <button
                    type="button"
                    onClick={() => nav.open(`signals:${p.code}`)}
                  >
                    Signale öffnen →
                  </button>
                </>
              ) : null}
            </Box>
          ))}
        </>
      )}
    </Kept>
  );
}

// --- validation and research log ---------------------------------------------------------------------

const HOURS: Record<number, string> = {
  24: "24 Stunden · erster Abgleich",
  168: "7 Tage · Stabilität",
  720: "30 Tage · Marktphasen",
};
const NEEDS: Record<string, string> = {
  positions: "Positionen",
  tokens: "Token",
  days: "Handelstage",
};
const MAIN: [StrategyId, string][] = [
  ["A", "A2"],
  ["B", "B3_60"],
  ["C", "C"],
  ["M", "M"],
];

function Verdicts({
  items,
  minimums,
}: {
  items: Record<string, VerdictItem>;
  minimums: Record<string, number>;
}) {
  return (
    <div className="sr-scroll" tabIndex={0} aria-label="Unabhängige Stichprobe">
      <table>
        <caption className="ck-sr">Unabhängige Stichprobe je Strategie</caption>
        <thead>
          <tr>
            <th scope="col">Strategie</th>
            <th scope="col">Signale</th>
            {Object.entries(minimums).map(([key, needed]) => (
              <th scope="col" key={key}>
                {NEEDS[key] ?? key} / {needed}
              </th>
            ))}
            <th scope="col">Netto SOL</th>
            <th scope="col">Urteil</th>
          </tr>
        </thead>
        <tbody>
          {MAIN.map(([id, variant]) => {
            const item = items[variant];
            if (!item) return null;
            return (
              <tr key={id}>
                <th scope="row">
                  <Letter id={id} />
                </th>
                <td>{num(item.signals)}</td>
                {Object.keys(minimums).map((key) => (
                  <td key={key}>
                    {num(
                      (item.figures as unknown as Record<string, number>)[
                        key
                      ] ?? 0,
                    )}
                  </td>
                ))}
                <td>
                  <Money value={item.figures.net} />
                </td>
                <td>{code(item.verdict)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export function ValidationView({ nav }: { nav: Navigation }) {
  const found = useRead<Validation>("strategy-research/validation");
  return (
    <Kept polled={found} what="Validierung">
      {(data) => (
        <>
          <Box title="Eingefrorene Regeln">
            <Metric label="Version" value={data.protocol.protocol} />
            <Metric label="Eingefroren" value={when(data.protocol.frozen_at)} />
            <Metric
              label="Beginn der unabhängigen Stichprobe"
              value={when(data.protocol.cutoff_at)}
            />
            <p className="sr-muted">
              Hauptfall: 30 Sek. Zeitversatz, 0,10 SOL, Standardkosten, Ausstieg
              nach 60 s, belegte Sicherheit. Alles davor ist Entwicklung und
              zählt nicht als Bestätigung.
            </p>
          </Box>
          <Box title="Zeitpunkte der Prüfung">
            {data.horizons.map((h) => (
              <div key={h.hours} className="sr-cover">
                <Metric
                  label={HOURS[h.hours] ?? `${h.hours} h`}
                  hint={`fällig ${when(h.due_at)}`}
                  value={<span className="sr-badge">{code(h.state)}</span>}
                />
                <Track
                  part={h.elapsed_share}
                  whole={1}
                  color="var(--ck-accent)"
                />
                {h.results?.bases.proven ? (
                  <Verdicts
                    items={h.results.bases.proven}
                    minimums={h.minimums}
                  />
                ) : null}
              </div>
            ))}
            <div className="sr-note">
              Verstrichene Zeit allein bestätigt nichts. Ein Urteil gibt es nur
              mit genügend Positionen, Token und Handelstagen.
            </div>
          </Box>
          <Box title="Bisher unabhängig beobachtet">
            <h3>Nur belegte Sicherheit</h3>
            <Verdicts
              items={data.interim.bases.proven ?? {}}
              minimums={data.horizons.at(-1)?.minimums ?? {}}
            />
            <h3>Theoretische Obergrenze</h3>
            <Verdicts
              items={data.interim.bases.theoretical ?? {}}
              minimums={data.horizons.at(-1)?.minimums ?? {}}
            />
          </Box>
          <Box title="Hypothesen">
            {data.hypotheses.map((h) => (
              <div key={h.id} className="sr-hypothesis">
                <header>
                  <b>
                    {h.id} · {h.question}
                  </b>
                  <span className="sr-badge">{code(h.status)}</span>
                </header>
                <small>{h.rule}</small>
              </div>
            ))}
            <button type="button" onClick={() => nav.open("patterns")}>
              Ergebnisse der Muster →
            </button>
          </Box>
          <Box title="Frühere Regelversionen">
            {data.protocols.map((p) => (
              <Metric
                key={p.protocol}
                label={p.protocol}
                value={`${when(p.frozen_at)}${p.current ? " · aktuell" : " · abgelöst"}`}
              />
            ))}
          </Box>
        </>
      )}
    </Kept>
  );
}

// --- methodology -----------------------------------------------------------------------------------

export function MethodologyView({ nav }: { nav: Navigation }) {
  const found = useRead<Methodology>("strategy-research/methodology");
  return (
    <Kept polled={found} what="Methodik">
      {(data) => {
        const c = data.rules.costs;
        const e = data.rules.entry;
        const need = data.observation_need;
        return (
          <>
            <Box title="Wie der Vergleich funktioniert">
              <p>
                Grundlage sind aufgezeichnete Trades echter Märkte. Feste Regeln
                erzeugen Signale nur aus Informationen, die zu diesem Zeitpunkt
                bekannt waren. Ein Kurs zählt nur, wenn der Zustand des Marktes
                zum Zeitpunkt belegt ist. Dazwischen wird nichts geschätzt.
              </p>
              <p>
                <b>Alle Fälle</b> nutzt je Strategie alle bewertbaren Signale.{" "}
                <b>Gemeinsame</b> beschränkt den Vergleich auf Fälle, die A, B,
                C und Momentum bewerten können: derselbe Markt im selben
                Abschnitt von {data.rules.case_seconds} s.
              </p>
              <p>
                Der Zeitversatz läuft vom Auslöser auf der Chain bis zum
                hypothetischen Einstieg. Er enthält Erkennung, Prüfung und
                Ausführung.
              </p>
              <p>
                <b>Zulässig</b> ist ein Einstieg nur mit belegter Sicherheit
                (höchstens {num(e.security_max_age / 60)} Min. alt), mindestens{" "}
                {sol(e.min_real_sol, 0)} SOL in der Kurve und höchstens{" "}
                {share(Number(e.max_top10), 0)} bei den zehn größten Haltern.
                Unbekannt ist nie zulässig.
              </p>
            </Box>
            <Box title="Kosten">
              <Metric
                label="Handelsgebühr"
                value="Gebührenstufe des Marktes"
                hint="aus den aufgezeichneten Trades"
              />
              <Metric
                label="Netzwerkgebühr"
                value={`${sol(c.base_fee, 6)} SOL je Transaktion`}
              />
              <Metric
                label="Prioritätsgebühr"
                value={`${sol(c.priority_fee, 6)} SOL je Transaktion`}
                hint="Median der aufgezeichneten Transaktionen"
              />
              <Metric
                label="Slippage je Seite (Annahme)"
                value={`${share(c.slippage_bps.standard / 10_000)} · Belastungstest ${share(c.slippage_bps.stress / 10_000)}`}
              />
              <Metric
                label="Fehlversuche (Annahme)"
                value={`${share(c.failed_attempts.standard, 0)} · Belastungstest ${share(c.failed_attempts.stress, 0)}`}
              />
              <Metric
                label="Preiswirkung"
                value="aus den Reserven der Kurve berechnet"
              />
              <p className="sr-muted">
                Brutto ist die Kursbewegung ohne Kosten. Jeder Kostenposten ist
                die Differenz zweier Rechnungen derselben Position, die Summe
                geht genau auf.
              </p>
            </Box>
            <Box title="Kennzahlen">
              <Metric label="ROI" value="Netto durch Summe der Einsätze" />
              <Metric
                label="Profitfaktor"
                value="Summe der Gewinne durch Summe der Verluste"
              />
              <Metric
                label="Drawdown"
                value="größter Rückgang der Summe vom Höchststand"
              />
              <Metric
                label="Erwartungswert"
                value="mittleres Netto je Position (Ø SOL)"
              />
              <Metric
                label="Unsicherheit"
                value="90-%-Intervall, Token als Einheit gezogen"
              />
              <p className="sr-muted">
                Positionen desselben Tokens hängen zusammen. Darum werden ganze
                Token gezogen, nicht einzelne Positionen.
              </p>
            </Box>
            <Box title="Ausstiegsregeln">
              {Object.entries(data.rules.exits).map(([key, item]) => (
                <Metric
                  key={key}
                  label={FILTER_TEXT.exit[key] ?? item.name}
                  hint={item.rule}
                  value=""
                />
              ))}
            </Box>
            <Box title="Datenquellen">
              {data.sources.map((s) => (
                <div key={s.source} className="sr-hypothesis">
                  <header>
                    <b>{s.name}</b>
                    <span className="sr-badge">
                      {num(s.trades)} Trades · {num(s.markets)} Märkte
                    </span>
                  </header>
                  <small>
                    Vorhanden: {s.states}. Fehlt: {s.missing}. Nutzung: {s.use}.
                  </small>
                </div>
              ))}
              <div className="sr-note">
                <b>Größte Lücke:</b> {need.why} Bisher belegt:{" "}
                {num(need.markets_with_security)} Märkte. Etwa{" "}
                {num(need.productive_per_day)} Märkte am Tag wären zu prüfen,
                geschätzt {num(need.expected_credits_per_day)} Credits. Das ist
                nicht beantragt und nicht aktiv.
              </div>
            </Box>
            <Box title="Agenten">
              {data.agents.agents.map((a) => (
                <div key={a.agent} className="sr-hypothesis">
                  <header>
                    <b>
                      {a.agent} · {a.role}
                    </b>
                    <span className="sr-badge">{code(a.verdict)}</span>
                  </header>
                  <small>{a.finding}</small>
                </div>
              ))}
              <p className="sr-muted">
                Kein Agent ist angebunden.{" "}
                {data.previous_agent_decisions.reason}
              </p>
            </Box>
            <button type="button" onClick={() => nav.open("validation")}>
              Validierung öffnen →
            </button>
          </>
        );
      }}
    </Kept>
  );
}
