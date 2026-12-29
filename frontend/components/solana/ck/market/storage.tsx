"use client";
import {
  bytes,
  count,
  moment,
  share,
  type StorageBasis,
  type StorageLevel,
  type StorageReport,
  type StorageScenario,
} from "@/lib/market";
import { Metric } from "../strategy/parts";
import { Live, None } from "./parts";
import { useKept } from "./use-kept";

// What the stored evaluations take, how fast that grows and what other ways of keeping
// them would save. It shows and explains; nothing here deletes, moves or switches.

type Report = Extract<StorageReport, { available: true }>;

const TONE: Record<StorageLevel, string | undefined> = {
  NORMAL: "good",
  WARNING: "warn",
  CRITICAL: "bad",
  EMERGENCY: "bad",
  UNKNOWN: undefined,
};
const BASIS: Record<StorageBasis, string> = {
  MEASURED: "gemessen",
  ESTIMATED: "geschätzt",
  SIMULATED: "simuliert",
  UNKNOWN: "unbekannt",
};
const WINDOW: Record<string, string> = {
  "1h": "aus einer Stunde hochgerechnet",
  "6h": "aus sechs Stunden hochgerechnet",
  "24h": "über 24 Stunden",
  "72h": "über drei Tage",
  "7d": "über sieben Tage",
  "30d": "über 30 Tage",
};
const GRADE: Record<StorageScenario["grade"], string> = {
  LOSSLESS: "Verlustfrei, geprüft",
  POTENTIALLY_LOSSY: "Möglicher Verlust",
  LOSSY: "Verlust von Belegen",
  NOT_VERIFIED: "Nicht nachgewiesen",
};
const LEFT: Record<string, string> = {
  NO_DAY_MEASURED: "Noch kein voller Tag gemessen",
  NOT_GROWING: "Im gemessenen Zeitraum kein Wachstum",
  MEASUREMENT_TOO_OLD: "Letzte Messung älter als 36 Stunden",
  FREE_SPACE_UNKNOWN: "Freier Speicher unbekannt",
};
const FILE: Record<string, string> = {
  NOT_CONFIGURED: "Es ist keine Messdatei eingerichtet.",
  NO_FILE: "Es ist noch keine Messung festgehalten.",
  READ: "Es ist noch keine Messung festgehalten.",
  FILE_TOO_LARGE: "Die Messdatei ist zu groß und wird nicht gelesen.",
};
const TABLES: Record<string, string> = {
  mi_score_history: "Bewertungsverlauf",
  mi_markets: "Aktueller Stand je Token",
  mi_decisions: "Beobachtungsentscheidungen",
  mi_intervals: "Zeitintervalle",
  mi_runs: "Durchläufe",
  mi_state: "Zwischenstände",
  mi_checkpoints: "Fortschrittsmarken",
  mi_pools: "Handelsplätze je Token",
};
const GROWTH = [
  ["low", "Niedrig"],
  ["expected", "Erwartet"],
  ["high", "Hoch"],
] as const;
const until = (value: number | null) =>
  value === null
    ? "über zwei Jahre"
    : value === 0
      ? "bereits erreicht"
      : `${count(value)} ${value === 1 ? "Tag" : "Tage"}`;

export function Storage() {
  const { polled, kept } = useKept<StorageReport>(
    "market-intelligence/storage",
    null,
  );
  return (
    <Live polled={polled} kept={kept} what="Speicher">
      {(data) => (
        <>
          <Now data={data} />
          <Growth data={data} />
          <Tables data={data} />
          <Ways data={data} />
        </>
      )}
    </Live>
  );
}

function Now({ data }: { data: Report }) {
  const { disk, database, forecast, level, file } = data;
  const left = forecast.days_left;
  return (
    <section className="sr-box">
      <h2>
        Speicherplatz{" "}
        <span className="mi-pill" data-tone={TONE[level.level]}>
          {level.text}
        </span>
      </h2>
      <Metric
        label="Frei auf dem Datenträger"
        hint={disk.total === null ? undefined : `von ${bytes(disk.total)}`}
        value={
          disk.free === null ? (
            <None why="Für diese Datenbank nicht feststellbar" />
          ) : (
            bytes(disk.free)
          )
        }
      />
      <Metric
        label="Market Intelligence"
        hint={`Gesamte Datenbank ${bytes(database.database_bytes)}`}
        value={bytes(database.schema_bytes)}
      />
      <Metric
        label={
          forecast.daily.total === null || forecast.daily.complete
            ? "Zuwachs je Tag, alle Datenbanken"
            : "Zuwachs je Tag, nur diese Datenbank"
        }
        hint={
          forecast.daily.window
            ? `${BASIS[forecast.daily.status]}, ${WINDOW[forecast.daily.window]}`
            : "braucht zwei Messungen"
        }
        value={
          forecast.daily.total === null ? (
            <None why="Noch nicht gemessen" />
          ) : (
            bytes(forecast.daily.total)
          )
        }
      />
      <Metric
        label="Bis der Datenträger voll ist"
        hint={
          left.days === null
            ? (LEFT[left.reason ?? ""] ?? "Nicht bestimmbar")
            : `geschätzt, falls jeder Tag wächst wie gemessen${left.at_most ? "; Zuwachs anderer Datenbanken unbekannt" : ""}`
        }
        value={
          left.days === null ? (
            <None why={LEFT[left.reason ?? ""] ?? "Nicht bestimmbar"} />
          ) : (
            `${left.at_most ? "höchstens " : ""}${until(left.days)}`
          )
        }
      />
      <p className="mi-foot">
        {file.last_at
          ? `Letzte festgehaltene Messung ${moment(file.last_at)}, insgesamt ${count(file.points)}.`
          : (FILE[file.status] ?? "Die Messdatei ist nicht lesbar.")}
        {file.skipped_lines > 0
          ? ` ${count(file.skipped_lines)} unlesbare Zeilen wurden übergangen.`
          : ""}{" "}
        Warnung unter {data.limits.WARNING.free_gb} GB oder{" "}
        {data.limits.WARNING.days} Tagen, kritisch unter{" "}
        {data.limits.CRITICAL.free_gb} GB oder {data.limits.CRITICAL.days}{" "}
        Tagen, Notstand unter {data.limits.EMERGENCY.free_gb} GB oder{" "}
        {data.limits.EMERGENCY.days} Tagen. Die Stufen informieren nur.
      </p>
    </section>
  );
}

function Growth({ data }: { data: Report }) {
  const { scenarios, basis } = data.forecast;
  const rest = scenarios.expected.includes_rest;
  return (
    <section className="sr-box">
      <h2>Zuwachs der Market Intelligence, geschätzt</h2>
      {basis.quality === "NONE" ? (
        <p className="mi-foot">
          Zu wenige vollständige Betriebsstunden für eine Prognose.
        </p>
      ) : (
        <>
          <div className="mi-scroll">
            <table className="mi-wide">
              <caption className="ck-sr">
                Geschätzter Zuwachs je Annahme
              </caption>
              <thead>
                <tr>
                  {[
                    "Annahme",
                    "je Tag jetzt",
                    "je Tag nach einer Woche",
                    "nach 30 Tagen",
                    "nach einem Jahr",
                    "bis zur Warnung",
                    "bis kritisch",
                  ].map((text) => (
                    <th key={text} scope="col">
                      {text}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {GROWTH.map(([key, name]) => {
                  const s = scenarios[key];
                  const reach = (value: number | null) =>
                    s.status === "UNKNOWN" ? (
                      <None why="Keine Prognose möglich" />
                    ) : data.disk.free === null ? (
                      <None why="Freier Speicher unbekannt" />
                    ) : (
                      until(value)
                    );
                  return (
                    <tr key={key}>
                      <th scope="row">
                        {name}
                        <small>{s.meaning}</small>
                      </th>
                      <td>{bytes(s.per_day_now)}</td>
                      <td>{bytes(s.per_day_settled)}</td>
                      <td>{bytes(s.added["30"])}</td>
                      <td>{bytes(s.added["365"])}</td>
                      <td>{reach(s.days_until.warning)}</td>
                      <td>{reach(s.days_until.critical)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="mi-foot">
            Grundlage: {count(basis.regular_hours)} reguläre Betriebsstunden
            {basis.quality === "THIN" ? ", noch wenig" : ""}. Die Tage bis zur
            Warnung rechnen {rest ? "mit" : "ohne"} Zuwachs der übrigen
            Datenbanken.
          </p>
        </>
      )}
    </section>
  );
}

function Tables({ data }: { data: Report }) {
  if (data.tables.length === 0) return null;
  return (
    <details className="mi-more">
      <summary>Größe je Tabelle</summary>
      <div className="mi-scroll">
        <table className="mi-wide">
          <caption className="ck-sr">Größe je Tabelle</caption>
          <thead>
            <tr>
              {[
                "Tabelle",
                "Zeilen",
                "Daten",
                "Ausgelagert",
                "Indizes",
                "Gesamt",
              ].map((text) => (
                <th key={text} scope="col">
                  {text}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data.tables.slice(0, 8).map((t) => (
              <tr key={t.name}>
                <th scope="row">
                  {TABLES[t.name] ?? t.name}
                  {TABLES[t.name] ? <small>{t.name}</small> : null}
                </th>
                <td>
                  {t.rows === null ? (
                    <None why="Noch nicht gezählt" />
                  ) : (
                    count(t.rows)
                  )}
                </td>
                <td>{bytes(t.heap)}</td>
                <td>{bytes(t.toast)}</td>
                <td>{bytes(t.indexes)}</td>
                <td>
                  <b>{bytes(t.total)}</b>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </details>
  );
}

function Ways({ data }: { data: Report }) {
  const found = data.simulation;
  return (
    <section className="sr-box">
      <h2>Aufbewahrung im Vergleich, simuliert</h2>
      {found === null ? (
        <p className="mi-foot">Es ist noch keine Simulation festgehalten.</p>
      ) : (
        <>
          <div className="mi-scroll">
            <table className="mi-wide">
              <caption className="ck-sr">Aufbewahrung im Vergleich</caption>
              <thead>
                <tr>
                  {[
                    "Verfahren",
                    "Nachweis",
                    "Bewertungsverlauf heute",
                    "gespart nach einem Jahr",
                    "Risiko",
                  ].map((text) => (
                    <th
                      key={text}
                      scope="col"
                      className={text === "Risiko" ? "mi-text" : undefined}
                    >
                      {text}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {found.scenarios.flatMap((s) =>
                  s.periods
                    ? s.periods
                        .filter((p) => [30, 90, 365].includes(p.days))
                        .map((p) => (
                          <Way
                            key={`${s.key}-${p.days}`}
                            item={{
                              ...s,
                              name: `Zeilen nach ${p.days} Tagen entfernen`,
                              sizes: p.sizes,
                            }}
                          />
                        ))
                    : [<Way key={s.key} item={s} />],
                )}
              </tbody>
            </table>
          </div>
          <p className="mi-foot">
            Simulation vom {moment(found.at)} über {count(found.sample.rows)}{" "}
            Zeilen aus {count(found.sample.markets)} Märkten. Nichts davon ist
            eingeschaltet, und es wurde nichts verändert.
          </p>
        </>
      )}
    </section>
  );
}

function Way({ item }: { item: StorageScenario }) {
  const year = item.sizes.horizons["365"];
  return (
    <tr>
      <th scope="row">
        {item.name}
        {item.recommended ? <small>Empfohlen</small> : null}
      </th>
      <td>
        <span
          className="mi-pill"
          data-tone={item.grade === "LOSSLESS" ? "good" : "bad"}
        >
          {GRADE[item.grade]}
        </span>
      </td>
      <td>
        {item.sizes.now ? (
          bytes(item.sizes.now.bytes)
        ) : (
          <None why="Nicht berechnet" />
        )}
      </td>
      <td>
        {year ? (
          <>
            <b>{bytes(year.saved)}</b>
            <small>{share(year.share, 0)}</small>
          </>
        ) : (
          <None why="Keine Prognose möglich" />
        )}
      </td>
      <td className="mi-text">{item.risk}</td>
    </tr>
  );
}
