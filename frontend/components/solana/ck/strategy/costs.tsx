"use client";
import { num, when } from "@/lib/cockpit";
import {
  AREA_NAMES,
  bytes,
  type Costs,
  READING_VERDICTS,
  RESULT_NAMES,
} from "@/lib/data-quality";
import { useRead } from "../shell";
import { Box, Kept, Metric, Stat } from "./parts";

// Costs: reserved, estimated and proven credits are three different things. A
// billed amount is shown only where the provider's counter was read.

type Ready = Extract<Costs, { available: true }>;

export function CostsView() {
  const found = useRead<Costs>("strategy-research/costs");
  return (
    <Kept polled={found} what="Kostenübersicht">
      {(data) => <Overview data={data} />}
    </Kept>
  );
}

function range(values: [number, number]): string {
  return `${num(values[0])} bis ${num(values[1])}`;
}

function Overview({ data }: { data: Ready }) {
  const r = data.calibration.readings;
  const [, ends] = r?.period.split("/") ?? [];
  const left = Math.max(0, data.limits.day - data.today.reserved);
  return (
    <>
      <Box title="Heute">
        <div className="sr-tiles">
          <Stat label="Reserviert" value={num(data.today.reserved)} />
          <Stat
            label="Geschätzte Abrechnung"
            value={num(data.today.expected)}
          />
          <Stat label="Noch verfügbar" value={num(left)} />
          <Stat
            label="Abrechnungsperiode bis"
            value={ends ? when(`${ends}T00:00:00Z`).split(",")[0] : "–"}
          />
        </div>
        <p className="sr-muted">
          Stand {data.computed_at ? when(data.computed_at) : "unbekannt"},
          UTC-Tag, Tagesgrenze {num(data.limits.day)}. Reserviert wird
          vorsichtig der höhere dokumentierte Preis. Die Schätzung nimmt den
          wahrscheinlichen Preis an.
        </p>
      </Box>
      <Box title="Je Datenquelle, Mittel je Tag">
        <div className="sr-scroll" tabIndex={0} aria-label="Je Datenquelle">
          <table>
            <caption className="ck-sr">
              Anfragen, Credits und Nutzen je Datenquelle
            </caption>
            <thead>
              <tr>
                <th scope="col">Quelle</th>
                <th scope="col">Anfragen</th>
                <th scope="col">Reserviert</th>
                <th scope="col">Geschätzt</th>
                <th scope="col">Tagesgrenze</th>
                <th scope="col">Daten</th>
              </tr>
            </thead>
            <tbody>
              {data.areas.map((a) => (
                <tr key={a.key}>
                  <th scope="row">
                    {AREA_NAMES[a.key] ?? a.key}
                    {a.basis === "PLANNED" ? " (geplant)" : ""}
                    <small>{a.insight}</small>
                  </th>
                  <td>{num(a.requests)}</td>
                  <td>{num(a.reserved)}</td>
                  <td>{num(a.expected)}</td>
                  <td>{a.cap ? num(a.cap) : "–"}</td>
                  <td>
                    {a.bytes
                      ? bytes(a.bytes)
                      : a.cpu_seconds !== undefined
                        ? `${num(Math.round(a.cpu_seconds))} s Rechenzeit`
                        : "–"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="sr-muted">
          {data.days.length
            ? `Gemessen an ${num(data.days.length)} vollen Tagen. „Geplant“ ist noch nicht freigegeben und kostet nichts.`
            : "Noch kein voller Tag mit gespeicherten Ledger-Werten."}{" "}
          Nicht noch einmal abgefragt in {data.avoided.days} Tagen:{" "}
          {num(data.avoided.known)} bekannte Transaktionen,{" "}
          {num(data.avoided.listings)} Listen, {num(data.avoided.cached)}{" "}
          Zwischenspeicher-Treffer.
        </p>
      </Box>
      <div className="sr-duo">
        <Box title="Reservierte Credits je Ergebnis">
          {Object.entries(data.per_result).map(([key, value]) => (
            <Metric
              key={key}
              label={`je ${RESULT_NAMES[key] ?? key}`}
              value={value === null ? "kein Ergebnis" : num(value)}
            />
          ))}
          <Metric
            label="Verschiedene beobachtete Märkte"
            value={
              data.distinct_markets === null
                ? "nicht aufgezeichnet"
                : num(data.distinct_markets)
            }
          />
          <p className="sr-muted">
            Alle reservierten Credits geteilt durch die Ergebnisse derselben
            Tage.
          </p>
        </Box>
        <Box title="Belegte Kosten">
          {r?.now ? (
            <>
              <Metric
                label="Letzte Ablesung beim Anbieter"
                hint={
                  r.now.last_reading_at
                    ? when(r.now.last_reading_at)
                    : undefined
                }
                value={
                  r.now.last_reading === null
                    ? "keine"
                    : `${num(r.now.last_reading)} Credits`
                }
              />
              <Metric
                label="Jetzt zu erwarten bei 1 Credit je Aufruf"
                value={range(r.now.dashboard_if_billed_1)}
              />
              <Metric
                label="Jetzt zu erwarten beim höheren Preis"
                value={range(r.now.dashboard_if_worst_case)}
              />
              <Metric
                label="Stand der Kalibrierung"
                value={READING_VERDICTS[r.now.verdict] ?? r.now.verdict}
              />
              <h3>Frühere Ablesungen</h3>
              {r.intervals
                .filter((i) => i.calls > 0)
                .map((i) => (
                  <Metric
                    key={i.from}
                    label={`+${num(i.delta)} Credits bei ${num(i.calls)} Aufrufen`}
                    hint={`${when(i.from)} bis ${when(i.to)}`}
                    value={READING_VERDICTS[i.verdict] ?? i.verdict}
                  />
                ))}
            </>
          ) : (
            <p className="sr-muted">Noch keine Auswertung der Ablesungen.</p>
          )}
        </Box>
      </div>
      <Box title="Drei Wege">
        <div className="sr-scroll" tabIndex={0} aria-label="Drei Wege">
          <table>
            <caption className="ck-sr">Vergleich der Budget-Szenarien</caption>
            <thead>
              <tr>
                <th scope="col">Szenario</th>
                <th scope="col">Höchstens je Tag</th>
                <th scope="col">Höchstens im Monat</th>
                <th scope="col">Wallet-Aufgaben je Tag</th>
                <th scope="col">Sicherheit im Betrieb</th>
                <th scope="col">Kurs nach dem Signal</th>
                <th scope="col">Freigabe</th>
              </tr>
            </thead>
            <tbody>
              {data.scenarios.map((s) => (
                <tr key={s.key}>
                  <th scope="row">
                    {s.key}: {s.name}
                  </th>
                  <td>{num(s.day_cap)}</td>
                  <td>{num(s.month_at_cap)}</td>
                  <td>
                    {s.enrichment_items === null
                      ? "–"
                      : num(Math.round(s.enrichment_items))}
                  </td>
                  <td>{s.security_live ? "ja" : "nein"}</td>
                  <td>{s.observed_after_signal ? "ja" : "zufällig"}</td>
                  <td>{s.needs.length ? s.needs.join(", ") : "keine"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="sr-muted">
          Alle drei bleiben unter {num(data.limits.day)} am Tag und{" "}
          {num(data.limits.month)} im Monat. Freigaben: E Reservierung nach
          Beleg, F Sicherheitsmessung, G Beobachtung und PumpSwap.
        </p>
      </Box>
    </>
  );
}
