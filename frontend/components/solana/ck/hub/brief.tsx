"use client";
import Link from "next/link";
import { ArrowRight } from "lucide-react";
import { num } from "@/lib/cockpit";
import {
  awayText,
  backupKnown,
  BACKUP_STATE,
  clockTime,
  dayTime,
  HREF,
  hubPath,
  type Operations,
} from "@/lib/intelligence";
import { Box } from "../strategy/parts";
import { useLive } from "../signals/parts";
import { Meter, Shown, State, toneOf } from "./parts";

const URGENT = ["DOWN", "STALE", "DEGRADED", "UNKNOWN"];

export function OperationsBrief() {
  const polled = useLive<Operations>(hubPath("operations"), 30_000);
  return (
    <Box
      title="Betrieb & Budget"
      aside={
        <Link className="hb-more" href={HREF.operations}>
          Details <ArrowRight size={14} aria-hidden="true" />
        </Link>
      }
    >
      <Shown polled={polled} what="Betrieb">
        {(data) => <Brief data={data} />}
      </Shown>
    </Box>
  );
}

function Brief({ data }: { data: Operations }) {
  const { services, budget, backup } = data;
  const count = new Map<string, number>();
  for (const item of services.items)
    count.set(item.state, (count.get(item.state) ?? 0) + 1);
  const urgent = services.items.filter((item) => URGENT.includes(item.state));
  const paused = services.items.filter(
    (item) => item.state === "WAITING_FOR_BUDGET",
  );
  const resume = paused.find((item) => item.resume_at)?.resume_at;
  return (
    <>
      <ul className="hb-counts">
        {[...count].map(([state, n]) => (
          <li key={state}>
            <State tone={toneOf(state)}>
              {num(n)} {services.names[state] ?? state}
            </State>
          </li>
        ))}
      </ul>
      {urgent.map((item) => (
        <p key={item.key} role="status">
          <b>{item.name}</b>: {item.text ?? item.state_name}
        </p>
      ))}
      {paused.length ? (
        <p className="sr-muted">
          Planmäßig pausiert: {paused.map((item) => item.name).join(", ")}
          {resume ? `. Weiter ab ${clockTime(resume)} Uhr` : ""}.
        </p>
      ) : null}
      <h3>Credits heute (UTC-Tag)</h3>
      {budget.available ? (
        <ul className="hb-budget">
          {budget.consumers
            .filter((item) => item.limit !== null)
            .map((item) => (
              <li key={item.key}>
                <span>
                  {item.name}
                  <b>
                    {num(item.reserved)} / {num(item.limit)}
                  </b>
                </span>
                <Meter
                  value={
                    item.reserved === null || !item.limit
                      ? null
                      : item.reserved / item.limit
                  }
                />
              </li>
            ))}
          <li>
            <span>
              Insgesamt reserviert
              <b>
                {num(budget.today.reserved)} / {num(budget.limits.day)}
              </b>
            </span>
            <Meter
              value={
                budget.today.reserved === null || !budget.limits.day
                  ? null
                  : budget.today.reserved / budget.limits.day
              }
            />
          </li>
        </ul>
      ) : (
        <p className="sr-muted" role="status">
          {awayText(budget.reason)}
        </p>
      )}
      <h3>Datensicherung</h3>
      {backupKnown(backup) ? (
        <p>
          <State tone={toneOf(backup.state)}>
            {BACKUP_STATE[backup.state] ?? backup.state}
          </State>{" "}
          {backup.last_success
            ? `letzte ${dayTime(backup.last_success.finished_at)}`
            : ""}
        </p>
      ) : (
        <p>
          <State tone={backup.reason === "UNREADABLE" ? "bad" : "warn"}>
            {backup.reason === "NOT_CONFIGURED"
              ? "Automatische Sicherung nicht eingerichtet"
              : awayText(backup.reason ?? "")}
          </State>
        </p>
      )}
    </>
  );
}
