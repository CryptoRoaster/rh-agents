"use client";
import { num } from "@/lib/cockpit";
import { span } from "@/lib/signals";
import {
  awayText,
  backupKnown,
  BACKUP_STATE,
  bytes,
  dayTime,
  type Backup,
} from "@/lib/intelligence";
import { State, toneOf } from "./parts";

// The local backup as it reports itself. There is no restore and no delete here.
export function BackupBox({ data }: { data: Backup }) {
  if (!backupKnown(data))
    return (
      <>
        <p role="status">
          <State tone={data.reason === "UNREADABLE" ? "bad" : "warn"}>
            {data.reason === "NOT_CONFIGURED"
              ? "Automatische Sicherung nicht eingerichtet"
              : awayText(data.reason ?? "")}
          </State>
        </p>
        <p className="sr-muted">
          {data.reason === "NOT_CONFIGURED"
            ? "Die Sicherung ist fertig entwickelt, aber auf diesem Rechner nicht freigegeben. Bis dahin gibt es nur die von Hand erstellten Sicherungen vor Schemaänderungen."
            : "Es wird kein älterer Stand als aktuell ausgegeben."}
        </p>
      </>
    );
  const done = data.last_success;
  const check = data.last_restore_check;
  const failed =
    data.last_attempt && data.last_attempt.state !== "OK"
      ? data.last_attempt
      : null;
  return (
    <>
      <p>
        <State tone={toneOf(data.state)}>
          {BACKUP_STATE[data.state] ?? data.state}
        </State>
      </p>
      <dl className="hb-facts">
        <div>
          <dt>Letzte erfolgreiche Sicherung</dt>
          <dd>
            {done ? dayTime(done.finished_at) : "keine"}
            {done ? <small>vor {span(done.age_seconds)}</small> : null}
          </dd>
        </div>
        <div>
          <dt>Größe</dt>
          <dd>{bytes(done?.size_bytes)}</dd>
        </div>
        <div>
          <dt>Nächster Lauf</dt>
          <dd>{dayTime(data.next_run_at)}</dd>
        </div>
        <div>
          <dt>Letzte Restore-Prüfung</dt>
          <dd>
            {check ? dayTime(check.at) : "keine"}
            {check ? (
              <small>
                {check.state === "PASSED" ? "bestanden" : "nicht bestanden"}
                {check.seconds === null ? "" : `, ${span(check.seconds)}`}
              </small>
            ) : null}
          </dd>
        </div>
        <div>
          <dt>Freier Speicher</dt>
          <dd>
            {bytes(data.free_bytes)}
            <small>Reserve {bytes(data.reserve_bytes)}</small>
          </dd>
        </div>
        <div>
          <dt>Prognose</dt>
          <dd>
            {data.forecast?.bytes_per_day
              ? `${bytes(data.forecast.bytes_per_day)} je Tag`
              : "noch nicht belegt"}
            {data.forecast?.days_until_reserve ? (
              <small>
                Reserve in {num(Math.floor(data.forecast.days_until_reserve))}{" "}
                Tagen erreicht
              </small>
            ) : null}
          </dd>
        </div>
      </dl>
      {failed ? (
        <p role="status">
          Letzter Versuch {dayTime(failed.started_at)}: {failed.error}
        </p>
      ) : null}
      {data.warnings.length ? (
        <ul className="hb-alerts" aria-label="Hinweise zur Sicherung">
          {data.warnings.map((item) => (
            <li key={item.code} data-level="warn">
              <span>{item.text}</span>
            </li>
          ))}
        </ul>
      ) : null}
      {data.gaps.length ? (
        <p>
          Sicherungslücken:{" "}
          {data.gaps
            .map((gap) => `${dayTime(gap.from)} bis ${dayTime(gap.until)}`)
            .join("; ")}
        </p>
      ) : null}
      {done ? (
        <div className="ck-table-wrap ck-stacked">
          <table>
            <thead>
              <tr>
                <th scope="col">Bestand</th>
                <th scope="col">Enthält</th>
                <th scope="col" className="ck-num">
                  Größe
                </th>
                <th scope="col" className="ck-num">
                  Datensätze
                </th>
                <th scope="col">Stand</th>
              </tr>
            </thead>
            <tbody>
              {done.datasets.map((item) => (
                <tr key={item.key}>
                  <td data-label="Bestand">
                    <b>{item.name}</b>
                    <small className="sr-mono">{item.database}</small>
                  </td>
                  <td data-label="Enthält">{item.modules.join(", ")}</td>
                  <td data-label="Größe" className="ck-num">
                    {bytes(item.size_bytes)}
                  </td>
                  <td data-label="Datensätze" className="ck-num">
                    {item.rows === null ? "–" : num(item.rows)}
                  </td>
                  <td data-label="Stand">{dayTime(item.taken_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      <p className="sr-muted">
        {num(data.backups)} Sicherungen vorhanden. Alte Sicherungen werden nicht
        gelöscht.
      </p>
    </>
  );
}
