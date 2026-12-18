// The operational dashboard's wording (RH-OPERATIONAL-DASHBOARD-01): what a
// recorded or interim pilot event and a role's state mean, in plain German.
// Every figure comes from the paper-trading API; nothing here is a fixture.
import {
  shortMint,
  sol,
  word,
  type RoleView,
  type TimelineEvent,
} from "./paper-trading";
import { untrustedText } from "./solana";

export const EVENT_KINDS: Record<string, string> = {
  TOKEN_DISCOVERED: "Token entdeckt",
  CANDIDATES_SCREENED: "Kandidaten geprüft",
  SECURITY_CONFIRMED: "Sicherheit bestätigt",
  SECURITY_REJECTED: "Sicherheit abgelehnt",
  FOLLOW_STARTED: "Kurve wird verfolgt",
  FOLLOW_ENDED: "Verfolgung beendet",
  SETUP_DETECTED: "Marktsetup erkannt",
  TRIGGER: "Auslöser",
  AGENT_VERDICT: "Agentenurteil",
  PAPER_BUY: "Virtueller Kauf",
  PAPER_SELL: "Virtueller Verkauf",
  RUN_ENDED: "Lauf beendet",
};

export function eventKind(kind: string): string {
  return EVENT_KINDS[kind] ?? untrustedText(kind, 40);
}

// One line per event: what happened, with its recorded facts only.
export function eventText(e: TimelineEvent): string {
  const token = e.mint ? ` ${shortMint(e.mint)}` : "";
  switch (e.kind) {
    case "TOKEN_DISCOVERED":
      return `Neuer Launch${token} in den Pool aufgenommen`;
    case "CANDIDATES_SCREENED": {
      const refusals = (e.refusals ?? [])
        .slice(0, 2)
        .map(([code, n]) => `${word(code)} ${n}`)
        .join(", ");
      return `${e.candidates ?? "?"} Kurven geprüft, ${e.passed ?? 0} bestanden${
        e.chosen ? `, gewählt ${shortMint(e.chosen)}` : ", keine gewählt"
      }${refusals ? ` · ${refusals}` : ""}`;
    }
    case "SECURITY_CONFIRMED":
      return `Holder-Prüfung${token}: Top-10-Anteil ${e.top10_share ?? "?"} im Limit`;
    case "SECURITY_REJECTED":
      return `Holder-Prüfung${token}: ${word(e.code)}${
        e.top10_share ? ` (Top-10-Anteil ${e.top10_share})` : ""
      }`;
    case "FOLLOW_STARTED":
      return `Verfolgung${token} gestartet`;
    case "FOLLOW_ENDED":
      return `Verfolgung${token} beendet: ${word(e.code)}`;
    case "SETUP_DETECTED":
      return `VECTOR-Setup auf Verfolgung ${e.follow ?? "?"}`;
    case "TRIGGER":
      return `PULSE löst auf Verfolgung ${e.follow ?? "?"} aus`;
    case "AGENT_VERDICT":
      return e.code === "ENTRY"
        ? `Alle Einstiegsbedingungen erfüllt (Verfolgung ${e.follow ?? "?"})`
        : `Kein Einstieg: ${(e.failed ?? []).map(word).join(", ") || "unbekannt"}`;
    case "PAPER_BUY":
      return `${e.rule ?? "?"}: virtueller Kauf${token} · ${sol(e.lamports ?? null)}`;
    case "PAPER_SELL":
      return `${e.rule ?? "?"}: virtueller Verkauf${token} · ${word(e.code)} · netto ${sol(
        e.net_lamports ?? null,
        { sign: true },
      )}`;
    case "RUN_ENDED":
      return `Lauf beendet: ${word(e.code)}`;
    default:
      return untrustedText(e.code, 80);
  }
}

export const ROLE_STATE: Record<RoleView["state"], string> = {
  EVALUATED: "Im Pilot ausgewertet",
  INTERIM: "Vorläufig im laufenden Piloten",
  NO_DECISION_INSTANT: "Kein Entscheidungszeitpunkt im Pilot",
  NOT_PRESENT: "Im Pilot nicht beteiligt",
  NO_DATA: "Keine Pilotdaten",
};

// The tone of an actor in the feed: a role keeps its card colour, the runner
// and the paper books get neutral ones.
export function actorTone(actor: string): string {
  return (
    {
      RUNNER: "slate",
      PAPER: "green",
    }[actor] ?? ""
  );
}
