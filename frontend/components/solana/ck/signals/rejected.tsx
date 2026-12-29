"use client";
import { signed, signedShare } from "@/lib/strategy";
import { num } from "@/lib/cockpit";
import {
  decimal,
  QUALITY,
  REJECTIONS,
  stamp,
  STATUS,
  tokenName,
  type Horizon,
  type Rejected,
} from "@/lib/signals";
import { Box, Pager } from "../strategy/parts";
import { Amount, Select, StatusBadge, StrategyText, type Nav } from "./parts";

const CARDS = [
  ["LOSS_AVOIDED", "Verlust vermieden", "Ergebnis wäre negativ gewesen"],
  ["MISSED", "Möglicherweise verpasst", "positiv, Sicherheit war belegt"],
  ["REQUIRED", "Fachlich erforderlich", "Ausschlusskriterium verletzt"],
  ["UNDECIDABLE", "Unentscheidbar", "Ausstieg oder Sicherheit fehlt"],
  ["NO_DATA", "Fehlende Daten", "kein belegter Einstieg"],
] as const;

const LATER = [
  ["300", "5 min"],
  ["3600", "1 h"],
  ["86400", "24 h"],
] as const;

function later(horizons: Record<string, Horizon>): string {
  const proven = LATER.filter(([key]) => horizons[key]?.status === "PROVEN");
  return proven.length === 0
    ? "nicht belegt"
    : proven
        .map(([key, text]) => `${text}: ${signedShare(horizons[key].change)}`)
        .join(" · ");
}

export function RejectedView({ data, nav }: { data: Rejected; nav: Nav }) {
  const { summary } = data;
  const reasons = Object.fromEntries(
    (summary?.reasons ?? []).map((x) => [x.key, `${x.name} (${x.count})`]),
  );
  const pending = summary?.classes.PENDING ?? 0;
  return (
    <>
      <div
        className="si-kpis"
        data-count="5"
        role="group"
        aria-label="Einordnung der Ablehnungen"
      >
        {CARDS.map(([key, text, hint]) => (
          <button
            key={key}
            type="button"
            className="si-kpi"
            aria-pressed={nav.filters.rejection === key}
            onClick={() =>
              nav.set({
                rejection: nav.filters.rejection === key ? "" : key,
              })
            }
          >
            <span>{text}</span>
            <b>{summary ? (summary.classes[key] ?? 0) : "–"}</b>
            <small>{hint}</small>
          </button>
        ))}
      </div>
      {summary ? (
        <div className="sr-box si-status">
          <dl>
            <div>
              <dt>Vermiedene Verluste, Summe</dt>
              <dd>
                <Amount value={summary.avoided} />
              </dd>
            </div>
            <div>
              <dt>Möglicherweise verpasst, Summe</dt>
              <dd>
                <Amount value={summary.missed} />
              </dd>
            </div>
            <div>
              <dt>Ergebnis noch offen</dt>
              <dd>
                {pending === 0 ? (
                  "0"
                ) : (
                  <button
                    type="button"
                    className="sr-link"
                    onClick={() => nav.set({ rejection: "PENDING" })}
                  >
                    {num(pending)}
                  </button>
                )}
              </dd>
            </div>
          </dl>
          <div className="si-chips" role="group" aria-label="Häufigste Gründe">
            <span className="sr-muted">Häufigste Gründe</span>
            {summary.reasons.slice(0, 5).map((x) => (
              <button
                key={x.key}
                type="button"
                aria-pressed={nav.filters.reason === x.key}
                onClick={() =>
                  nav.set({
                    reason: nav.filters.reason === x.key ? "" : x.key,
                  })
                }
              >
                {x.name} <b>{num(x.count)}</b>
              </button>
            ))}
          </div>
          <p className="sr-muted">
            Zählung über den gesamten Bestand, nicht über die Auswahl. Summen:
            hypothetisches Netto der belegten Fälle bei 0,10 SOL Einsatz.
            Überlappende Signale eines Tokens zählen einzeln.
          </p>
        </div>
      ) : null}
      <Box
        title="Abgelehnte und abgelaufene Signale"
        aside={
          <Select
            label="Grund"
            all="Alle Gründe"
            value={nav.filters.reason ?? ""}
            options={reasons}
            onChange={(reason) => nav.set({ reason })}
          />
        }
      >
        {data.items.length === 0 ? (
          <div className="sr-empty">
            {data.total === 0
              ? "Keine Ablehnung passt zu dieser Auswahl."
              : "Diese Seite gibt es in der Auswahl nicht mehr. Bitte zurückblättern."}
          </div>
        ) : (
          <div className="ck-table-wrap ck-stacked si-table si-wrap">
            <table>
              <caption className="ck-sr">
                Abgelehnte Signale mit Grund und späterem Verlauf
              </caption>
              <thead>
                <tr>
                  {["Token", "Strategie", "Grund", "Nicht erfüllt"].map((x) => (
                    <th key={x} scope="col">
                      {x}
                    </th>
                  ))}
                  <th scope="col" className="ck-num">
                    Score damals
                  </th>
                  <th scope="col" className="ck-num">
                    Späterer Kurs
                  </th>
                  <th scope="col" className="ck-num">
                    Ergebnis netto
                  </th>
                  <th scope="col">Einordnung</th>
                  <th scope="col">Daten</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((item) => (
                  <tr
                    key={item.key}
                    onClick={() => nav.set({ signal: item.key }, true)}
                  >
                    <td data-label="Token">
                      <button
                        type="button"
                        className="sr-link sr-mono"
                        title={item.mint}
                        aria-label={`Signal ${tokenName(item)} öffnen`}
                        onClick={(event) => {
                          event.stopPropagation();
                          nav.set({ signal: item.key }, true);
                        }}
                      >
                        {tokenName(item)}
                      </button>
                      <small>{stamp(item.signal_at)}</small>
                    </td>
                    <td data-label="Strategie">
                      <StrategyText id={item.strategy} />
                    </td>
                    <td data-label="Grund" data-wide>
                      {item.reason_text}
                    </td>
                    <td data-label="Nicht erfüllt" data-wide>
                      <span className="si-chips">
                        {item.failed.slice(0, 3).map((gate) => (
                          <StatusBadge
                            key={gate.key}
                            status={gate.status}
                            text={`${gate.name}: ${STATUS[gate.status] ?? gate.status}`}
                          />
                        ))}
                        {item.failed.length > 3 ? (
                          <span className="sr-muted">
                            +{item.failed.length - 3}
                          </span>
                        ) : null}
                      </span>
                    </td>
                    <td data-label="Score damals" className="ck-num">
                      {decimal(item.score)} / {item.possible ?? "–"}
                    </td>
                    <td data-label="Späterer Kurs" className="ck-num">
                      {later(item.horizons)}
                    </td>
                    <td data-label="Ergebnis netto" className="ck-num">
                      {item.result?.parts ? (
                        <Amount value={item.result.parts.net} />
                      ) : (
                        "nicht belegt"
                      )}
                    </td>
                    <td data-label="Einordnung">
                      {REJECTIONS[item.rejection ?? ""] ??
                        item.rejection_name ??
                        "–"}
                    </td>
                    <td data-label="Daten">
                      {QUALITY[item.quality] ?? item.quality}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <Pager
          offset={data.offset}
          limit={data.limit}
          total={data.total}
          onChange={(offset) => {
            const page = Math.floor(offset / data.limit) + 1;
            nav.set({ seite: page > 1 ? String(page) : "" });
          }}
        />
      </Box>
      {summary && summary.filters.length > 0 ? (
        <Box title="Was jede Prüfung gekostet und verhindert hat">
          <div className="ck-table-wrap ck-stacked">
            <table>
              <thead>
                <tr>
                  <th scope="col">Prüfung</th>
                  <th scope="col" className="ck-num">
                    Nicht bestanden
                  </th>
                  <th scope="col" className="ck-num">
                    davon offen
                  </th>
                  <th scope="col" className="ck-num">
                    allein ausschlaggebend
                  </th>
                  <th scope="col" className="ck-num">
                    Verluste verhindert
                  </th>
                  <th scope="col" className="ck-num">
                    Gewinne ausgeschlossen
                  </th>
                  <th scope="col" className="ck-num">
                    Mittel, aufgehalten
                  </th>
                  <th scope="col" className="ck-num">
                    Mittel, durchgelassen
                  </th>
                </tr>
              </thead>
              <tbody>
                {summary.filters.map((row) => (
                  <tr key={row.key}>
                    <td data-label="Prüfung">{row.name}</td>
                    <td data-label="Nicht bestanden" className="ck-num">
                      {row.stopped}
                    </td>
                    <td data-label="davon offen" className="ck-num">
                      {row.open}
                    </td>
                    <td data-label="allein ausschlaggebend" className="ck-num">
                      {row.alone}
                    </td>
                    <td data-label="Verluste verhindert" className="ck-num">
                      {row.losses_avoided}
                    </td>
                    <td data-label="Gewinne ausgeschlossen" className="ck-num">
                      {row.gains_excluded}
                    </td>
                    <td data-label="Mittel, aufgehalten" className="ck-num">
                      {signed(row.mean_stopped, 4)}
                    </td>
                    <td data-label="Mittel, durchgelassen" className="ck-num">
                      {signed(row.mean_passed, 4)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="sr-muted">
            Gesamter Bestand der aktuellen Regelversion, Netto in SOL je Fall
            mit belegtem Ausstieg. Ein Signal kann mehrere Prüfungen verfehlen,
            die Zeilen lassen sich nicht addieren. Ein späterer Anstieg macht
            eine nicht bestandene Sicherheitsprüfung nicht falsch.
          </p>
        </Box>
      ) : null}
    </>
  );
}
