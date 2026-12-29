"use client";
import {
  PHASES,
  signalPath,
  STRATEGIES,
  type Methodology,
} from "@/lib/signals";
import { useRead } from "../shell";
import { Read } from "../ui";
import { Box } from "../strategy/parts";
import { Row, StrategyText, type Nav } from "./parts";

const PLAIN: Record<string, string> = {
  market: "Liquidität, regelmäßiger Handel und Alter des Tokens.",
  wallets: "Wie die beteiligten Wallets vor dem Signal abgeschnitten haben.",
  consensus: "Wie viele vermutlich unabhängige Gruppen gekauft haben.",
  confirmation: "Ob Volumen und Käufe des Marktes das Signal stützen.",
  history: "Wie frühere Fälle derselben Strategie nach Kosten endeten.",
  reward: "Verhältnis von durchschnittlichem Gewinn zu Verlust.",
  execution: "Ob ein kleiner Einsatz ohne große Preiswirkung handelbar war.",
};
const STATE: Record<string, string> = {
  OBSERVED: "Der Auslöser einer Strategie wurde erkannt.",
  UNDER_REVIEW: "Die Pflichtprüfungen laufen.",
  WAITING_FOR_EVIDENCE:
    "Ein Beleg fehlt. Er kann bis zum Ablauf noch eintreffen.",
  REJECTED: "Mindestens eine Pflichtprüfung ist nicht bestanden.",
  EXPIRED: "Die Gültigkeit endete, bevor alles belegt war.",
  PAPER_SIGNAL: "Alle Pflichtprüfungen bestanden. Kein Handel, nur Rechnung.",
  PAPER_OPEN: "Hypothetischer Einstieg ist belegt, der Ausstieg steht aus.",
  PAPER_CLOSED: "Einstieg und Ausstieg sind mit echten Marktständen belegt.",
  UNRESOLVED: "Der Marktstand beim Ausstieg ist nicht belegt. Kein Ergebnis.",
  INVALIDATED: "Vor dem Einstieg trat ein Ausschlussgrund ein.",
};

const sentence = (text: string) =>
  `${text.charAt(0).toUpperCase()}${text.slice(1)}.`;

export function MethodView({ nav }: { nav: Nav }) {
  const polled = useRead<Methodology>(signalPath("methodology"));
  return (
    <Read polled={polled} what="Methodik">
      {(data) => (
        <>
          <Box title="Fünf Strategien">
            {STRATEGIES.map((id) => (
              <div key={id} className="si-method">
                <StrategyText id={id} />
                <p>
                  {sentence(data.strategies[id].rule)}{" "}
                  <span className="sr-muted">
                    {data.strategies[id].origin === "research"
                      ? "Eingefrorene Regel aus Strategy Research, unverändert."
                      : "Neue Hypothese dieser Ansicht."}
                  </span>
                </p>
                <button
                  type="button"
                  className="sr-link"
                  onClick={() => nav.set({ ansicht: "", strategy: id }, true)}
                >
                  Zugehörige Signale
                </button>
              </div>
            ))}
          </Box>
          <div className="si-two">
            <Box title="Zustände eines Signals">
              {Object.entries(data.states).map(([key, name]) => (
                <p key={key} className="si-term">
                  <b>{name}</b> {STATE[key]}
                </p>
              ))}
            </Box>
            <Box title="Score, höchstens 100 Punkte">
              {data.components.map((part) => (
                <p key={part.key} className="si-term">
                  <b>
                    {part.name}, {part.of}
                  </b>{" "}
                  {PLAIN[part.key]}
                  {part.not_applicable.length > 0
                    ? ` Entfällt bei ${part.not_applicable.join(" und ")}.`
                    : ""}
                </p>
              ))}
              <p className="sr-muted">
                Der Score ordnet Signale. Er ist keine Gewinnwahrscheinlichkeit
                und ersetzt keine Pflichtprüfung.
              </p>
            </Box>
            <Box title="Erwartungswert und Unsicherheit">
              <p>
                Der Erwartungswert ist das mittlere Nettoergebnis früherer Fälle
                derselben Strategie, die vor der Entscheidung beendet waren.
                Gewinner und Verlierer zählen gleich.
              </p>
              <p>
                Das 90-%-Intervall entsteht durch wiederholtes Ziehen ganzer
                Token, damit viele Signale eines Tokens nicht als viele Beweise
                gelten. Reicht es unter null, ist ein Gewinn nicht belegt.
              </p>
              <p>
                Ungeklärte Ausstiege werden genannt und zusätzlich als
                Totalverlust gerechnet, nie mit null angesetzt.
              </p>
            </Box>
            <Box title="Kosten und Ausführung">
              <p>
                Einstieg erst nach der Verzögerung und zum dann belegten
                Marktstand. Abgezogen werden Handelsgebühr, Creator-Gebühr,
                Preiswirkung, Slippage, Netzwerk- und Prioritätsgebühr. Jeder
                Posten zählt einmal.
              </p>
              <p>
                Slippage, Prioritätsgebühr und Fehlversuche sind Annahmen. Die
                ungünstige Ausführung rechnet mit höheren Werten, Trinkgeld und
                Kontomiete.
              </p>
            </Box>
            <Box title="Datenqualität und Grenzen">
              <p>
                „Vollständig“: Das Fenster vor dem Signal ist lückenlos belegt.
                „Lückenhaft“: Es fehlen Nachrichten oder die Beobachtung begann
                zu spät. „Nachträglich“: Ein Teil wurde erst später geladen.
              </p>
              <p>
                Beobachtet wird eine Auswahl von Märkten, überwiegend neue
                Launches auf der Bonding Curve. PumpSwap-Trades und Social-Daten
                fehlen weitgehend. Wallet-Gruppen sind Vermutungen.
              </p>
              <p>
                Marktphasen: {Object.values(PHASES).join(", ")}. Zu wenige oder
                lückenhafte Trades ergeben „Unbekannt“.
              </p>
            </Box>
            <Box title="Validierungsstufen">
              {Object.values(data.stages).map((name) => (
                <p key={name} className="si-term">
                  <b>{name}</b>
                </p>
              ))}
              <p className="sr-muted">
                Bestätigen kann nur die Vorwärtsprüfung: Fälle nach dem
                Einfrieren der Regeln, mindestens{" "}
                {data.hypotheses[0]?.minimums.positions} Positionen in{" "}
                {data.hypotheses[0]?.minimums.tokens} Token an{" "}
                {data.hypotheses[0]?.minimums.days} Tagen.
              </p>
            </Box>
          </div>
          <Box title="Pflichtprüfungen und Vergleichsregeln">
            <p>{Object.values(data.gates).join(" · ")}</p>
            {Object.entries(data.baselines).map(([key, item]) => (
              <Row key={key} label={item.name}>
                {sentence(item.rule)}
              </Row>
            ))}
            <Row label="Regelversion">
              <span className="sr-mono">{data.rules_version}</span>
            </Row>
          </Box>
        </>
      )}
    </Read>
  );
}
