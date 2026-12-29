"use client";
import { useState } from "react";
import Link from "next/link";
import {
  ChartScatter,
  Radar as RadarIcon,
  Wallet,
  type LucideIcon,
} from "lucide-react";
import { short } from "@/lib/cockpit";
import { decimal, signalsHref, tokenName } from "@/lib/signals";
import {
  activityHref,
  awayText,
  dayTime,
  hubPath,
  INFLUENCE,
  type Activities as Feed,
  type Activity,
  type AgentEntry,
  type Protocol,
} from "@/lib/intelligence";
import { readSolana } from "@/lib/solana";
import { Box, Segments } from "../strategy/parts";
import { StateBadge, StrategyMark, useLive } from "../signals/parts";
import { Shown, Source } from "./parts";

const KINDS = [
  ["", "Alle"],
  ["market", "Märkte"],
  ["wallet", "Wallets"],
  ["signal", "Signale"],
] as const;
type Kind = (typeof KINDS)[number][0];
const ICON: Record<Activity["kind"], LucideIcon> = {
  market: ChartScatter,
  wallet: Wallet,
  signal: RadarIcon,
};
const PAGE = 12;

export function Activities() {
  const [kind, setKind] = useState<Kind>("");
  return (
    <Box
      title="Aktivitäten"
      aside={
        <Segments
          label="Art der Aktivität"
          options={KINDS}
          value={kind}
          onChange={setKind}
        />
      }
    >
      <List key={kind} kind={kind} />
    </Box>
  );
}

function List({ kind }: { kind: Kind }) {
  const polled = useLive<Feed>(
    hubPath("activity", { kind, limit: PAGE }),
    30_000,
  );
  // Once older events are asked for, the list holds still: a page that moves on
  // underneath would leave a hole between the new and the older events.
  const [pages, setPages] = useState<Feed[]>([]);
  const [state, setState] = useState<"idle" | "loading" | "failed">("idle");
  const more = async (shown: Feed[], next: NonNullable<Feed["next"]>) => {
    setState("loading");
    try {
      const page = await readSolana<Feed>(
        hubPath("activity", { kind, limit: PAGE, ...next }),
      );
      setPages([...shown, page]);
      setState("idle");
    } catch {
      setState("failed");
    }
  };
  return (
    <Shown polled={polled} what="Aktivitäten">
      {(data) => {
        const shown = pages.length ? pages : [data];
        const items = shown.flatMap((page) => page.items);
        const next = shown[shown.length - 1].next;
        const away = Object.entries(data.missing);
        return (
          <>
            {away.map(([name, reason]) => (
              <p key={name} className="sr-muted" role="status">
                {name === "signal" ? "Signale" : "Märkte und Wallets"} fehlen in
                dieser Liste. {awayText(reason)}
              </p>
            ))}
            {items.length === 0 ? (
              <div className="sr-empty">Keine Aktivität aufgezeichnet.</div>
            ) : (
              <ol className="hb-feed">
                {items.map((item) => (
                  <Entry key={item.id} item={item} />
                ))}
              </ol>
            )}
            {next ? (
              <button
                type="button"
                disabled={state === "loading"}
                onClick={() => void more(shown, next)}
              >
                {state === "loading"
                  ? "Wird geladen …"
                  : state === "failed"
                    ? "Nicht geladen, erneut versuchen"
                    : "Ältere anzeigen"}
              </button>
            ) : null}
            {pages.length ? (
              <button type="button" onClick={() => setPages([])}>
                Neueste anzeigen
              </button>
            ) : null}
          </>
        );
      }}
    </Shown>
  );
}

function Entry({ item }: { item: Activity }) {
  const Icon = ICON[item.kind];
  const href = activityHref(item);
  const what = item.wallet
    ? short(item.wallet)
    : item.mint
      ? tokenName({ symbol: item.symbol ?? null, mint: item.mint })
      : "";
  return (
    <li>
      <time dateTime={item.at}>{dayTime(item.at)}</time>
      <Icon size={15} aria-hidden="true" />
      <span>
        {href ? <Link href={href}>{what || "öffnen"}</Link> : what} {item.text}
      </span>
    </li>
  );
}

// What the rule-based roles recorded about the latest signals. The roles come from
// the register the backend runs with; no language model is asked for any of it.
export function AgentLog() {
  const polled = useLive<Protocol>(hubPath("agents", { limit: 6 }));
  const [at, setAt] = useState(0);
  return (
    <Box title="Agentenprotokoll">
      <Shown polled={polled} what="Agentenprotokoll">
        {(part) => (
          <Source part={part} what="Agentenprotokoll">
            {(data) => {
              const chosen = data.items[Math.min(at, data.items.length - 1)];
              if (!chosen)
                return (
                  <div className="sr-empty">
                    Noch keine Entscheidung aufgezeichnet.
                  </div>
                );
              const { signal } = chosen;
              return (
                <>
                  <label className="hb-pick">
                    <span>Signal</span>
                    <select
                      value={Math.min(at, data.items.length - 1)}
                      onChange={(event) => setAt(Number(event.target.value))}
                    >
                      {data.items.map((item, index) => (
                        <option key={item.signal.key} value={index}>
                          {`${dayTime(item.signal.signal_at)} · ${tokenName(item.signal)} · Strategie ${item.signal.strategy}`}
                        </option>
                      ))}
                    </select>
                  </label>
                  <p className="hb-signal">
                    <StrategyMark id={signal.strategy} />
                    <StateBadge
                      column={signal.column}
                      text={signal.state_name}
                    />
                    <span>
                      Score {decimal(signal.score)} von {signal.possible ?? "–"}
                    </span>
                    <Link
                      href={signalsHref({
                        signal: signal.key,
                        reiter: "agents",
                      })}
                    >
                      Vollständiges Protokoll
                    </Link>
                  </p>
                  <ul className="hb-agents">
                    {chosen.agents.map((entry) => (
                      <Agent
                        key={entry.agent}
                        entry={entry}
                        verdict={data.verdicts[entry.verdict] ?? entry.verdict}
                      />
                    ))}
                  </ul>
                </>
              );
            }}
          </Source>
        )}
      </Shown>
    </Box>
  );
}

function Agent({ entry, verdict }: { entry: AgentEntry; verdict: string }) {
  return (
    <li data-influence={entry.influence}>
      <details>
        <summary>
          <b>{entry.agent}</b>
          <span>{entry.reason}</span>
          <em>{verdict}</em>
        </summary>
        <dl>
          <dt>Zuständigkeit</dt>
          <dd>{entry.task}</dd>
          <dt>Einfluss</dt>
          <dd>{INFLUENCE[entry.influence] ?? entry.influence}</dd>
          <dt>Belege</dt>
          <dd>{entry.evidence.length ? entry.evidence.join(", ") : "keine"}</dd>
          <dt>Fehlend</dt>
          <dd>
            {entry.missing.length ? entry.missing.join(", ") : "nichts benannt"}
          </dd>
          <dt>Zeitpunkt</dt>
          <dd>{dayTime(entry.at)}</dd>
        </dl>
      </details>
    </li>
  );
}
