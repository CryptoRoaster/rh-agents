"use client";
import { num } from "@/lib/cockpit";
import { dayTime, type MethodReport } from "@/lib/intelligence";
import { Block, EvidenceClass, Strategy, Table } from "./evidence";

// How far the figures carry. What somebody could have acted on, what only has a price and
// what nobody can tell stand apart, and no reader has to add them up.

const SIDE = {
  RUNNING: "Betrieb, gemessen",
  FAST: "schnelle Erkennung, simuliert",
  MIXED: "beide zusammen, teils gemessen, teils simuliert",
} as const;
const SLOW: Record<string, string> = {
  ASSUMED: "angenommene Dauer",
  SLOW_5: "jeder Schritt fünfmal langsamer",
  SLOW_10: "jeder Schritt zehnmal langsamer",
  SLOW_STEP: "nur alle 30 s nachgesehen",
};
const WAY: Record<string, string> = {
  FASTER_AND_EXISTING:
    "laufender Dienst, Verarbeitung und vorhandene Daten zusammen",
  WITHOUT_A_NEW_SOURCE: "alles ohne neue Quelle",
  EVERYTHING: "alles zusammen",
};

const answers = (value: { yes: number; unknown: number }) => (
  <>
    {num(value.yes)}
    <small>
      {value.unknown ? `${num(value.unknown)} unsicher` : "keiner unsicher"}
    </small>
  </>
);

export function Method({ data }: { data: MethodReport }) {
  return (
    <>
      <p className="sr-muted">
        Aus dem gespeicherten Bericht, Datenstand {dayTime(data.at)} Uhr.
      </p>
      <Groups data={data} />
      <SinceService data={data.since_service} />
      <Lookahead data={data.lookahead} />
      <Obstacles data={data.obstacles} />
      <Block title="Hängt die schnelle Erkennung an der angenommenen Dauer?">
        <p>
          <EvidenceClass state="SIMULATED" /> Jede Zeile ist neu nachgespielt.
          Gemessen ist im Betrieb keine davon.
        </p>
        <Table
          head={["Annahme", "gefunden", "vor Ablauf gespeichert", "verloren"]}
          rows={Object.entries(data.slower).map(([key, row]) => ({
            key,
            cells: [
              SLOW[key] ?? key,
              num(row.found),
              num(row.in_time),
              num(row.lost),
            ],
          }))}
        />
      </Block>
      <Holdout data={data.holdout} />
    </>
  );
}

const WAITS: Record<string, string> = {
  RULE_NOT_REPRODUCIBLE:
    "nicht durchführbar, die festgelegte Regel ist mit diesem Stand nicht mehr nachstellbar.",
  OUTAGES_UNKNOWN:
    "nicht durchgeführt, Ausfälle der Aufzeichnung sind nicht geprüft.",
  RULE_NEEDS_ITS_OWN_RECORDING:
    "nicht durchführbar, die Regel braucht eine eigene Aufzeichnung.",
  LOOK_ALREADY_TAKEN:
    "bereits durchgeführt, vorgesehen ist genau eine Auswertung.",
  TOO_FEW_CASES: "nicht durchgeführt, zu wenige vollständig prüfbare Fälle.",
};

function Holdout({ data }: { data: MethodReport["holdout"] }) {
  const { explored } = data;
  const change = explored?.usable_trades_per_1000_s0
    ? explored.usable_trades_per_1000 / explored.usable_trades_per_1000_s0 - 1
    : null;
  return (
    <p>
      Unabhängige Prüfung der gewählten Regeln:{" "}
      {data.state === "READY"
        ? "genug ungesehene Daten, noch nicht ausgewertet."
        : ((data.reason && WAITS[data.reason]) ??
          `nicht durchgeführt, zu wenig ungesehene Daten. Frühestens ${dayTime(data.earliest)} Uhr.`)}
      {data.needs_its_own_recording &&
      data.reason !== "RULE_NEEDS_ITS_OWN_RECORDING"
        ? " Die Regel müsste dafür selbst aufzeichnen: aus der Aufzeichnung des Betriebs lässt sie sich nicht beurteilen."
        : ""}
      {change !== null && change < -0.1
        ? ` Schon auf den bekannten Daten verfehlt sie in der Simulation ein Kriterium: ${Math.round(-change * 100)} % weniger auswertbare Trades je Credit als die simulierte heutige Regel, erlaubt sind 10 %.`
        : ""}
    </p>
  );
}

function Groups({ data }: { data: MethodReport }) {
  return (
    <>
      <p>
        Ausführbar heißt: jede Pflichtprüfung bestanden, rechtzeitig
        gespeichert, Belege vorher da, Einstieg 30 Sekunden nach der Speicherung
        belegt und noch in der Gültigkeit. Explorativ bepreisbar heißt:
        rechtzeitig gespeichert, Belege vorher da, Einstieg 30 Sekunden nach der
        Speicherung noch in der Gültigkeit, Ein- und Ausstieg haben einen Kurs.
        Ob Prüfungen offen oder abgelehnt sind, zählt dabei nicht: Das ist kein
        Signal, dem jemand hätte folgen können.
      </p>
      {data.not_comparable ? (
        <p>
          In keiner Gruppe: {num(data.not_comparable)} gespeicherte Signale, die
          einen nachträglich eingelesenen Trade nutzten, ihren eigenen oder
          einen älteren.
        </p>
      ) : null}
      <Table
        head={[
          "Vergleichsgruppe",
          "Signale",
          "davon unabhängig, höchstens",
          "qualifiziert",
          "ausführbar",
          "explorativ bepreisbar",
        ]}
        rows={data.groups.map((row) => ({
          key: `${row.group}-${row.side}`,
          cells: [
            <span key="name">
              <b>
                {row.group} {row.name}
              </b>
              <small>{SIDE[row.side] ?? "Herkunft unbekannt"}</small>
            </span>,
            num(row.signals),
            num(row.independent),
            num(row.qualified),
            answers(row.executable),
            answers(row.exploratory),
          ],
        }))}
      />
    </>
  );
}

// What was received before the service ran waited for its start, not for a faster one.
function SinceService({ data }: { data: MethodReport["since_service"] }) {
  return (
    <Block title="Was eine schnellere Erkennung seit dem Start des Signaldienstes ändert">
      {data ? (
        <>
          <p>
            Nur Signale, die ab {dayTime(data.from)} Uhr eingingen.{" "}
            {num(data.before)} ältere zählen hier nicht: Sie warteten auf den
            Dienst, nicht auf eine schnellere Erkennung.
          </p>
          <Table
            head={[
              "Strategie",
              "Signale",
              "rechtzeitig, Betrieb gemessen",
              "rechtzeitig, schnell simuliert",
            ]}
            rows={data.rows.map((row) => ({
              key: row.strategy,
              cells: [
                <Strategy key="s" id={row.strategy} />,
                num(row.signals),
                `${num(row.in_time_running)}${
                  row.in_time_running_open === null
                    ? ", Unsicherheit nicht angegeben"
                    : row.in_time_running_open
                      ? `, ${num(row.in_time_running_open)} unsicher`
                      : ""
                }`,
                num(row.in_time_fast),
              ],
            }))}
          />
        </>
      ) : (
        <p>Dieser Bericht trennt die Zeit vor dem Dienst nicht ab.</p>
      )}
    </Block>
  );
}

function Lookahead({ data }: { data: MethodReport["lookahead"] }) {
  const kinds = Object.keys(data.kinds);
  return (
    <Block title="Belege, die erst nach dem angegebenen Zeitpunkt entstanden">
      <p>
        <EvidenceClass state={data.state} /> {num(data.signals)} Signale
        geprüft. Nachgespielt ohne die späteren Belege ändern sich{" "}
        <b>{num(data.verdict_changed)}</b> Urteile und bei{" "}
        {num(data.checks_changed)} Signalen einzelne Prüfungen
        {data.trigger_gone === undefined
          ? ""
          : `; bei ${num(data.trigger_gone)} Signalen fehlt dann der Auslöser${
              data.trigger_gone_at_both
                ? ` (bei ${num(data.trigger_gone_at_both)} davon auch zu Beginn des Laufs)`
                : ""
            }`}
        .
        {data.verdict_not_comparable
          ? ` ${num(data.verdict_not_comparable)} Urteile sind nicht vergleichbar, weil eine ihrer Quellen nicht nachgespielt wird.`
          : ""}
      </p>
      <Table
        head={["Einordnung des stärksten Befunds", "Signale"]}
        rows={kinds.map((key) => ({
          key,
          cells: [data.kinds[key], num(data.strongest[key])],
        }))}
      />
      <Table
        head={["Strategie und Beleg", "genutzt", "später", "unsicher", "offen"]}
        rows={data.rows
          .filter((row) => row.CONFIRMED || row.POSSIBLE || row.NO_PROOF)
          .map((row) => ({
            key: `${row.strategy}-${row.source}`,
            cells: [
              <span key="name">
                <Strategy id={row.strategy} />
                <small>{data.sources[row.source]}</small>
              </span>,
              num(row.used),
              num(row.CONFIRMED as number),
              num(row.POSSIBLE as number),
              num(row.NO_PROOF as number),
            ],
          }))}
      />
      <p className="sr-muted">{data.note}</p>
    </Block>
  );
}

function Obstacles({ data }: { data: MethodReport["obstacles"] }) {
  return (
    <Block title="Was einer vollständigen Prüfung im Weg steht">
      {(["OPERATED", "FAST"] as const).map((side) => {
        const own = data[side];
        if (!own) return null;
        return (
          <div key={side}>
            <h4>
              {side === "FAST" ? "Schnelle Erkennung, nicht aktiv" : "Betrieb"}{" "}
              <EvidenceClass
                state={side === "FAST" ? "SIMULATED" : "MEASURED"}
              />
            </h4>
            <Table
              head={[
                "Hindernis",
                "betroffen",
                "allein",
                "dann prüfbar, hypothetisch",
                "Abhilfe",
              ]}
              rows={own.rows.map((row) => ({
                key: row.obstacle,
                cells: [
                  row.name,
                  num(row.affected),
                  num(row.alone),
                  row.if_removed ? num(row.if_removed.fully_checkable) : "–",
                  <span key="way" className="hb-wrap">
                    {own.ways[row.way]}
                  </span>,
                ],
              }))}
            />
            <p>
              Hypothetisch höchstens zusätzlich vollständig prüfbar, von{" "}
              {num(own.signals)}:{" "}
              {Object.entries(own.if_improved)
                .map(
                  ([key, value]) =>
                    `${WAY[key] ?? own.ways[key]} ${num(value.fully_checkable)}`,
                )
                .join(" · ")}
            </p>
            <p className="sr-muted">{own.note}</p>
          </div>
        );
      })}
    </Block>
  );
}
