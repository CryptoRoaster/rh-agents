"use client";
import { useState, type ReactNode } from "react";
import {
  apiNote,
  label,
  num,
  short,
  when,
  type Evidence,
  plain,
} from "@/lib/cockpit";
import {
  analysisQueuePath,
  analysisRunCounts,
  isSolanaAddress,
  walletsPath,
  type AnalysisQueuePage,
  type FundingEdge,
  type RiskLevel,
  type WalletAnalysis,
  type WalletDetail,
  type WalletFunding,
  type WalletPage,
  type WalletRow,
  type WalletSummary,
} from "@/lib/solana";
import type { Polled } from "../../use-poll";
import { useRead } from "../shell";
import {
  Breakdown,
  Details,
  Empty,
  Facts,
  Failed,
  Figure,
  Figures,
  Loading,
  Panel,
  Read,
  Table,
  Tag,
} from "../ui";
import { edgeProof, relationLabel, WalletGraphView } from "../wallet-graph";
import { EnrichmentPanel } from "../wallet-enrichment";
import { CapturePanel } from "../capture-quality";
import { SystemPanel } from "../system-status";
import { OperationPanel } from "../wallet-operation";
import { WalletIntelligence } from "../wallet-intelligence";
import { TradeDataPanel, WalletTradesView } from "../wallet-trades";
import { TraderTable, WalletKeyFigures } from "../wallet-traders";

// Wallet Intelligence: the global wallet database (creators, roles, evidenced
// funding relations) and the coverage of its funding analysis. Read-only:
// nothing here starts an analysis, assesses, labels, trades or signs. Every
// statement keeps three cases apart: belegt (evidenced), teilweise abgedeckt
// (partial history) and unbekannt (not analysed or not readable).

const PAGE = 25;

const KINDS: Record<string, string> = {
  PROGRAM: "Programm",
  TOKEN_MINT: "Token-Mint",
  CURVE_ACCOUNT: "Kurvenkonto",
  PDA: "PDA (programmabgeleitet)",
  SIGNING_KEY: "Signierschlüssel",
};

const ROLES: Record<string, string> = {
  CURVE_CREATOR: "Ersteller laut Kurvenkonto (On-Chain)",
  EVENT_CREATOR: "Ersteller laut Ereignis",
  CREATE_SIGNER_CLAIMED: "Signierer laut Provider-Angabe",
  TRADER: "Handelnde Wallet",
  MINT_AUTHORITY: "Mint-Authority",
  FREEZE_AUTHORITY: "Freeze-Authority",
  FUNDER: "Geldgeber",
  FUNDED: "Finanzierte Wallet",
  INCIDENT_PARTICIPANT: "An Vorfall beteiligt",
};

const RISKS: Record<RiskLevel, string> = {
  UNKNOWN: "Unbekannt (nicht bewertet, nicht risikofrei)",
  CLEAN_HISTORY: "Unauffällige Historie im geprüften Umfang",
  WATCHLIST: "Beobachtungsliste",
  SUSPICIOUS: "Verdächtig",
  LINKED_RISK: "Verbunden mit markierter Wallet",
  CONFIRMED_RUG: "Dokumentierter Rug",
};

const VERIFICATION: Record<string, string> = {
  VERIFIED_ONCHAIN: "On-Chain verifiziert",
  VERIFIED_ONCHAIN_ACCOUNT: "On-Chain-Konto verifiziert",
  PROVIDER_CLAIMED: "Nur Provider-Angabe",
  EXTERNAL_UNVERIFIED: "Extern, unverifiziert",
  UNVERIFIED: "Unverifiziert",
};

const RUN_STATUS: Record<string, string> = {
  FINISHED: "Abgeschlossen",
  RUNNING: "Läuft",
  STOPPED: "Gestoppt",
  FAILED: "Fehlgeschlagen",
};

const QUEUE_STATE: Record<string, string> = {
  QUEUED: "Wartend",
  RUNNING: "In Arbeit",
  DONE: "Erledigt",
  SKIPPED: "Übersprungen",
};

function text(map: Record<string, string>, code: string | null | undefined) {
  if (code === null || code === undefined || code === "") return "Unbekannt";
  return map[code] ?? label(code);
}

function riskEvidence(level: RiskLevel | null | undefined): Evidence {
  return !level || level === "UNKNOWN" ? "missing" : "context";
}

// History coverage, mapped onto the three cases.
const COVERAGE: Record<string, { evidence: Evidence; text: string }> = {
  HISTORY_COMPLETE: {
    evidence: "measured",
    text: "Belegt: Historie vollständig gelesen",
  },
  HISTORY_PARTIAL: {
    evidence: "pending",
    text: "Teilweise abgedeckt: Historie unterbrochen",
  },
  HISTORY_TRUNCATED: {
    evidence: "pending",
    text: "Teilweise abgedeckt: ältere Historie nicht gelesen",
  },
  HISTORY_UNAVAILABLE: {
    evidence: "missing",
    text: "Unbekannt: Historie nicht lesbar",
  },
  ANALYSIS_PENDING: {
    evidence: "missing",
    text: "Unbekannt: noch nicht analysiert",
  },
  ANALYSIS_BUDGET_EXHAUSTED: {
    evidence: "missing",
    text: "Unbekannt: Analysebudget erschöpft",
  },
};

function coverage(code: string) {
  return (
    COVERAGE[code] ?? {
      evidence: "missing" as Evidence,
      text: `Unbekannt: ${plain(code, 40)}`,
    }
  );
}

// The English counts of a run summary in German, word for word.
const RUN_WORDS: [RegExp, string][] = [
  [/\bplanned\b/, "geplant"],
  [/\battempted\b/, "versucht"],
  [/\banalysed\b/, "vollständig analysiert"],
  [/\bpartially\b/, "teilweise"],
  [/\bnot reached\b/, "nicht erreicht"],
  [/\(legacy summary\)/, "(alte Zusammenfassung, Version 1)"],
  [/\(summary v2, recounted\)/, "(Zusammenfassung v2, neu gezählt)"],
];

export function germanRunCounts(
  summary: Parameters<typeof analysisRunCounts>[0],
): string {
  return RUN_WORDS.reduce(
    (result, [pattern, german]) => result.replace(pattern, german),
    analysisRunCounts(summary),
  );
}

interface CoverageCounts {
  eligible: number;
  analysed: number;
  partial: number;
  unknown: number;
  attempted: number | null;
  stopped: number | null;
}

// Analysed means a history read completely. A partial history and a stopped
// request are never counted as an analysis.
function coverageCounts(analysis: WalletAnalysis): CoverageCounts {
  const progress = analysis.progress;
  if (progress)
    return {
      eligible: progress.eligible ?? analysis.eligible_creators,
      analysed: progress.analysed,
      partial: progress.partially_analysed,
      unknown: progress.pending,
      attempted: progress.attempted,
      stopped: progress.stopped,
    };
  return {
    eligible: analysis.eligible_creators,
    analysed: analysis.analysed_eligible,
    partial:
      analysis.partially_analysed_eligible ?? analysis.partially_analysed,
    unknown: analysis.not_analysed,
    attempted: null,
    stopped: null,
  };
}

function Address({ value }: { value: string }) {
  return (
    <span className="ck-mono" title={plain(value, 44)}>
      {short(plain(value, 44))}
    </span>
  );
}

function Fixture() {
  return <Tag evidence="excluded">Fixture (synthetisch)</Tag>;
}

// --- page --------------------------------------------------------------------

export function WalletArea() {
  const summary = useRead<WalletSummary>("wallets/summary");
  return (
    <>
      <div className="ck-banner" role="note">
        <strong>Laufübergreifend.</strong>
        <span>
          Die Wallet-Datenbank ist laufübergreifend: Trade-Historien aus den
          Stream-Aufzeichnungen und der Anreicherung, das Ersteller-Register aus
          den importierten Launches (LIVE01, LIVE02). Die Laufauswahl oben gilt
          hier nicht.
        </span>
      </div>
      <Read polled={summary} what="Wallet-Datenbank">
        {(data) =>
          data.available ? (
            <Workspace summary={data} />
          ) : (
            <Empty>
              <strong>Wallet-Datenbank nicht eingerichtet.</strong>{" "}
              {apiNote(data.reason, 160)} Ohne Datenbank gibt es keine
              Wallet-Aussage, auch keine Entwarnung.
            </Empty>
          )
        }
      </Read>
    </>
  );
}

function Workspace({ summary }: { summary: WalletSummary }) {
  const analysis = useRead<WalletAnalysis>("wallets/analysis");
  const [selected, setSelected] = useState<string | null>(null);
  return (
    <>
      <WalletIntelligence />
      <EnrichmentPanel />
      <WalletKeyFigures />
      <TraderTable selected={selected} onSelect={setSelected} />
      {selected !== null && isSolanaAddress(selected) ? (
        <WalletDetailPanel address={selected} onSelect={setSelected} />
      ) : null}
      <TradeDataPanel />
      <KeyFigures summary={summary} analysis={analysis} />
      <ProofLegend />
      <WalletList selected={selected} onSelect={setSelected} />
      <AnalysisPanel analysis={analysis} />
      {/* How it runs comes after what it knows. */}
      <SystemPanel />
      <OperationPanel />
      <CapturePanel />
    </>
  );
}

// --- key figures ------------------------------------------------------------------

function CoverageFigure({ analysis }: { analysis: Polled<WalletAnalysis> }) {
  if (analysis.state === "loading")
    return (
      <Figure
        value="…"
        label="Analyse-Abdeckung der Ersteller"
        evidence="pending"
        hint="wird gelesen"
      />
    );
  if (analysis.state === "error" || analysis.data.available === false)
    return (
      <Figure
        value="unbekannt"
        label="Analyse-Abdeckung der Ersteller"
        evidence="missing"
        hint="Funding-Analyse nicht lesbar"
      />
    );
  const counts = coverageCounts(analysis.data);
  return (
    <Figure
      value={`${num(counts.analysed)} / ${num(counts.eligible)}`}
      label="Ersteller vollständig analysiert"
      evidence="measured"
      hint={`Teilweise abgedeckt: ${num(counts.partial)} · Unbekannt (nicht analysiert): ${num(counts.unknown)}`}
    />
  );
}

function KeyFigures({
  summary,
  analysis,
}: {
  summary: WalletSummary;
  analysis: Polled<WalletAnalysis>;
}) {
  const creators = summary.creators;
  const edges = summary.funding_edges;
  const labels = Object.entries(summary.external_labels?.by_label ?? {});
  const risks = Object.entries(summary.risk_levels ?? {});
  return (
    <Panel
      title="Ersteller-Register"
      id="wallet-figures"
      aside={
        summary.rules_version ? (
          <span className="ck-note">
            Regelwerk {plain(summary.rules_version, 24)}
          </span>
        ) : null
      }
    >
      <Figures>
        <Figure
          value={num(summary.wallets?.total)}
          label="Registrierte Wallets"
          evidence="context"
          hint={`Ersteller, Signer, Geldgeber aller Läufe; davon ${num(summary.service_wallets)} Dienst-Wallets`}
        />
        <Figure
          value={num(creators?.verified_onchain)}
          label="Ersteller, on-chain verifiziert"
          evidence="measured"
          hint={`wiederholt: ${num(creators?.repeat_verified)}`}
        />
        <Figure
          value={num(creators?.provider_claim_only)}
          label="Ersteller nur laut Provider"
          evidence="context"
          hint={`nicht on-chain bestätigt; Provider-Angaben gesamt: ${num(creators?.claimed_by_provider)}`}
        />
        <Figure
          value={num(edges?.real)}
          label="Belegte Funding-Kanten"
          evidence="measured"
          hint={`zusätzlich ${num(edges?.fixture)} synthetische Fixture-Kanten, nicht gezählt`}
        />
        <CoverageFigure analysis={analysis} />
      </Figures>
      <p>
        <Tag evidence="missing">Unbekannt</Tag> heißt nicht bewertet. Unbekannt
        ist nicht risikofrei.{" "}
        {summary.risk_note ? (
          <span className="ck-note">{apiNote(summary.risk_note)}</span>
        ) : null}
      </p>
      {creators?.launches_claim_differs_from_onchain ? (
        <p className="ck-note">
          Bei {num(creators.launches_claim_differs_from_onchain)} Launches
          weicht der vom Provider gemeldete Ersteller vom On-Chain-Ersteller ab.{" "}
          {creators.note ? apiNote(creators.note) : null}
        </p>
      ) : null}
      {summary.missing_evidence && summary.missing_evidence.length > 0 ? (
        <div>
          <h3>Fehlende Belege</h3>
          <ul aria-label="Fehlende Belege">
            {summary.missing_evidence.map((item) => (
              <li key={item}>{apiNote(item, 200)}</li>
            ))}
          </ul>
        </div>
      ) : null}
      <Details summary="Reputationsstufen und externe Labels">
        <h3>Reputationsstufen laut Schnittstelle</h3>
        <Facts
          items={risks.map(([level, count]) => [
            text(RISKS, level),
            num(count),
          ])}
        />
        <h3>Externe Labels (unverifiziert)</h3>
        {labels.length === 0 ? (
          <p className="ck-note">Keine externen Labels.</p>
        ) : (
          <Facts
            items={labels.map(([name, count]) => [plain(name, 48), num(count)])}
          />
        )}
        {summary.external_labels?.note ? (
          <p className="ck-note">
            {apiNote(summary.external_labels.note, 200)}
          </p>
        ) : null}
        {summary.sources && summary.sources.length > 0 ? (
          <>
            <h3>Quellen</h3>
            <ul>
              {summary.sources.map((source) => (
                <li key={source.source_key}>
                  {plain(source.label, 60)} · {plain(source.kind, 24)}
                  {source.is_fixture ? (
                    <>
                      {" "}
                      <Fixture />
                    </>
                  ) : null}
                </li>
              ))}
            </ul>
          </>
        ) : null}
      </Details>
    </Panel>
  );
}

function ProofLegend() {
  const rows: [Evidence, string, ReactNode][] = [
    [
      "measured",
      "Belegt",
      "Kante mit Transaktionssignatur auf bestätigtem oder finalisiertem Block, oder eine vollständig gelesene Historie. Evidenzklasse: Gemessen.",
    ],
    [
      "pending",
      "Teilweise abgedeckt",
      "Historie nur zum Teil gelesen (abgeschnitten oder unterbrochen) oder Finalität offen. Aussagen gelten nur für den gelesenen Teil.",
    ],
    [
      "missing",
      "Unbekannt",
      "Nicht analysiert oder nicht lesbar. Fehlender Beleg heißt weder „kein Geldgeber“ noch „unauffällig“.",
    ],
    [
      "excluded",
      "Fixture (synthetisch)",
      "Testdaten. Sie belegen nichts auf der Chain und zählen nie zur Abdeckung.",
    ],
  ];
  return (
    <Panel title="So lesen Sie die Belege" id="wallet-legend">
      <dl
        className="ck-facts"
        aria-label="Legende: Belegt, Teilweise abgedeckt, Unbekannt"
      >
        {rows.map(([evidence, name, meaning]) => (
          <div key={name} style={{ display: "contents" }}>
            <dt>
              <Tag evidence={evidence}>{name}</Tag>
            </dt>
            <dd>{meaning}</dd>
          </div>
        ))}
      </dl>
      <p className="ck-note">
        Eine Verbindung zu einer markierten Wallet ist eine Beziehung, kein
        Betrugsbeweis. Ein gemeinsamer Geldgeber ist kein Beweis gemeinsamer
        Kontrolle.
      </p>
    </Panel>
  );
}

// --- wallet list ------------------------------------------------------------------

function WalletList({
  selected,
  onSelect,
}: {
  selected: string | null;
  onSelect: (address: string) => void;
}) {
  const [creatorsOnly, setCreatorsOnly] = useState(true);
  const [offset, setOffset] = useState(0);
  const [entry, setEntry] = useState("");
  const [entryError, setEntryError] = useState<string | null>(null);
  const page = useRead<WalletPage>(walletsPath(creatorsOnly, offset));
  const open = () => {
    const value = entry.trim();
    if (!isSolanaAddress(value)) {
      setEntryError(
        "Keine gültige Solana-Adresse: erwartet werden 32 bis 44 Base58-Zeichen (ohne 0, O, I und l). Es wurde keine Anfrage gesendet.",
      );
      return;
    }
    setEntryError(null);
    onSelect(value);
  };
  const more = page.state === "ready" && page.data.has_more;
  return (
    <Panel title="Ersteller-Register: Wallets" id="wallet-list">
      <div className="ck-toolbar">
        <button
          type="button"
          className="ck-button"
          aria-pressed={creatorsOnly}
          onClick={() => {
            setCreatorsOnly((value) => !value);
            setOffset(0);
          }}
        >
          Nur Ersteller
        </button>
        <button
          type="button"
          className="ck-button"
          disabled={offset === 0}
          onClick={() => setOffset((value) => Math.max(0, value - PAGE))}
        >
          Zurück
        </button>
        <button
          type="button"
          className="ck-button"
          disabled={!more}
          onClick={() => setOffset((value) => value + PAGE)}
        >
          Weiter
        </button>
        <label>
          Adresse direkt öffnen
          <input
            type="text"
            value={entry}
            spellCheck={false}
            autoComplete="off"
            aria-invalid={entryError !== null}
            aria-describedby={entryError ? "wallet-entry-error" : undefined}
            onChange={(event) => setEntry(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter") open();
            }}
          />
        </label>
        <button type="button" className="ck-button" onClick={open}>
          Wallet öffnen
        </button>
      </div>
      {entryError ? (
        <p
          id="wallet-entry-error"
          role="alert"
          className="ck-banner"
          data-tone="error"
        >
          {entryError}
        </p>
      ) : null}
      <Read polled={page} what="Wallet-Liste">
        {(data) =>
          data.items.length === 0 ? (
            <Empty>
              Keine Wallets auf dieser Seite
              {creatorsOnly ? " (Filter: nur Ersteller)" : ""}.
            </Empty>
          ) : (
            <>
              <Table
                caption="Wallets"
                head={[
                  { text: "Adresse" },
                  { text: "Art" },
                  { text: "Rollen" },
                  { text: "Launches on-chain / Provider", numeric: true },
                  { text: "Funding-Abdeckung" },
                  { text: "Reputation laut Schnittstelle" },
                ]}
              >
                {data.items.map((row) => (
                  <tr
                    key={row.address}
                    aria-selected={row.address === selected}
                  >
                    <td>
                      <button
                        type="button"
                        className="ck-row-button ck-mono"
                        aria-label={`Wallet ${short(row.address)} im Detail öffnen`}
                        onClick={() => onSelect(row.address)}
                      >
                        {short(plain(row.address, 44))}
                      </button>
                      {row.is_fixture ? (
                        <>
                          {" "}
                          <Fixture />
                        </>
                      ) : null}
                    </td>
                    <td>{text(KINDS, row.address_kind)}</td>
                    <td className="ck-wide">
                      {row.roles.length
                        ? row.roles.map((role) => text(ROLES, role)).join(", ")
                        : "–"}
                    </td>
                    <td className="ck-num">
                      {num(row.creator_launches)} / {num(row.claimed_launches)}
                    </td>
                    <td>
                      <RowCoverage row={row} />
                    </td>
                    <td>
                      <Tag evidence={riskEvidence(row.risk_level)}>
                        {text(RISKS, row.risk_level)}
                      </Tag>
                    </td>
                  </tr>
                ))}
              </Table>
              <p className="ck-note">
                Einträge {num(data.offset + 1)} bis{" "}
                {num(data.offset + data.items.length)}
                {data.has_more ? "; weitere Seiten vorhanden" : ""}.
              </p>
            </>
          )
        }
      </Read>
    </Panel>
  );
}

// The funding-history coverage of one listed wallet: complete, partial or
// unknown, from the wallet's own checkpoint. An API without the field (older
// backend) falls back to the analysis time only.
function RowCoverage({ row }: { row: WalletRow }) {
  if (row.history_coverage === undefined)
    return row.last_analyzed_at ? (
      <>Analysiert {when(row.last_analyzed_at)}</>
    ) : (
      <Tag evidence="missing">nicht analysiert</Tag>
    );
  if (row.history_coverage === null)
    return <Tag evidence="missing">Unbekannt: noch nicht analysiert</Tag>;
  const state = coverage(row.history_coverage);
  return (
    <>
      <Tag evidence={state.evidence}>{state.text}</Tag>
      {row.history_coverage_fixture ? (
        <>
          {" "}
          <Fixture />
        </>
      ) : null}
      {row.last_analyzed_at ? (
        <span className="ck-note"> {when(row.last_analyzed_at)}</span>
      ) : null}
    </>
  );
}

// --- wallet detail ------------------------------------------------------------------

function WalletDetailPanel({
  address,
  onSelect,
}: {
  address: string;
  onSelect: (address: string) => void;
}) {
  const detail = useRead<WalletDetail>(`wallets/${address}`);
  return (
    <Panel title="Wallet-Detail" id="wallet-detail">
      <p role="status" aria-live="polite">
        Im Detail: <span className="ck-mono">{plain(address, 44)}</span>
      </p>
      {detail.state === "loading" ? (
        <Loading what="Wallet" />
      ) : detail.state === "error" ? (
        detail.message === "HTTP 404" ? (
          <Empty>
            <strong>Diese Adresse ist nicht als Wallet erfasst.</strong>
            Sie steht nicht in der Wallet-Datenbank. Das ist{" "}
            <Tag evidence="missing">Unbekannt</Tag>, keine Entwarnung. Funding
            und Graph unten zeigen, was zu ihr belegt ist.
          </Empty>
        ) : (
          <Failed what="Wallet" message={detail.message} />
        )
      ) : (
        <DetailBody detail={detail.data} />
      )}
      <WalletTradesView address={address} />
      <FundingView address={address} />
      <WalletGraphView address={address} onSelect={onSelect} />
    </Panel>
  );
}

function launchRelation(
  relation: WalletDetail["launches"][number]["relation"],
) {
  if (relation === "ONCHAIN_CREATOR") return "Ersteller laut On-Chain";
  if (relation === "ONCHAIN_CREATOR_FIELD_DISPUTED")
    return "On-Chain-Erstellerfeld, von anderen Lesungen bestritten";
  return "Signierer nur laut Provider-Angabe";
}

function DetailBody({ detail }: { detail: WalletDetail }) {
  const reputation = detail.reputation;
  return (
    <div style={{ display: "grid", gap: 16 }}>
      <Facts
        items={[
          ["Art", text(KINDS, detail.address_kind)],
          ["Verifikation", text(VERIFICATION, detail.verification)],
          ["Zuerst gesehen", when(detail.first_seen_at)],
          ["Zuletzt gesehen", when(detail.last_seen_at)],
          [
            "Zuletzt analysiert",
            detail.last_analyzed_at ? (
              when(detail.last_analyzed_at)
            ) : (
              <Tag evidence="missing">Unbekannt: nicht analysiert</Tag>
            ),
          ],
          ["Datenstand", when(detail.as_of)],
        ]}
      />
      {detail.analysis_note ? (
        <p className="ck-note">
          Analysehinweis: {apiNote(detail.analysis_note)}
        </p>
      ) : null}
      <section aria-label="Reputation laut Schnittstelle">
        <h3>Reputation laut Schnittstelle</h3>
        <p>
          <Tag evidence={riskEvidence(reputation.current)}>
            {text(RISKS, reputation.current)}
          </Tag>{" "}
          <span className="ck-note">{apiNote(reputation.note)}</span>
        </p>
        {reputation.history.length === 0 ? (
          <p className="ck-note">
            Nie bewertet: Unbekannt ist nicht risikofrei.
          </p>
        ) : (
          <ul>
            {reputation.history.map((item) => (
              <li key={item.id}>
                {when(item.assessed_at)} · {plain(item.kind, 24)} ·{" "}
                {text(RISKS, item.level)} · Konfidenz{" "}
                {plain(item.confidence, 24)} · {plain(item.rationale, 160)}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section aria-label="Rollen">
        <h3>Rollen</h3>
        {detail.roles.length === 0 ? (
          <p className="ck-note">Keine Rolle erfasst.</p>
        ) : (
          <ul>
            {detail.roles.map((role, index) => (
              <li key={`${role.role}-${role.launch_mint ?? ""}-${index}`}>
                {text(ROLES, role.role)} ·{" "}
                {text(VERIFICATION, role.verification)}
                {role.launch_mint ? (
                  <>
                    {" "}
                    · Launch <Address value={role.launch_mint} />
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        )}
        {detail.roles_truncated ? (
          <p className="ck-note">Gekürzt: mehr Rollen als gezeigt.</p>
        ) : null}
      </section>
      <section aria-label="Launches dieser Wallet">
        <h3>Launches</h3>
        {detail.launches.length === 0 ? (
          <p className="ck-note">Kein Launch dieser Wallet zugeordnet.</p>
        ) : (
          <Table
            caption="Launches dieser Wallet"
            head={[
              { text: "Mint" },
              { text: "Beziehung zum Ersteller" },
              { text: "Modus" },
              { text: "Erstellerstatus" },
              { text: "Preisqualität" },
              { text: "Vergleichbare Fenster", numeric: true },
            ]}
          >
            {detail.launches.map((launch) => (
              <tr key={launch.mint}>
                <td>
                  <Address value={launch.mint} />
                  {launch.is_fixture ? (
                    <>
                      {" "}
                      <Fixture />
                    </>
                  ) : null}
                </td>
                <td>{launchRelation(launch.relation)}</td>
                <td>{label(launch.launch_mode)}</td>
                <td>{text(VERIFICATION, launch.creator_status)}</td>
                <td>{label(launch.price_quality)}</td>
                <td className="ck-num">
                  {launch.outcomes.filter((item) => item.comparable).length} von{" "}
                  {launch.outcomes.length}
                </td>
              </tr>
            ))}
          </Table>
        )}
        {detail.launches_truncated ? (
          <p className="ck-note">Gekürzt: mehr Launches als gezeigt.</p>
        ) : null}
      </section>
      <section aria-label="Vorfälle und Dienstrollen">
        <h3>Vorfälle</h3>
        {detail.incidents.length === 0 ? (
          <p className="ck-note">
            Kein dokumentierter Vorfall mit dieser Wallet. Das ist keine
            Entwarnung.
          </p>
        ) : (
          <ul>
            {detail.incidents.map((item) => (
              <li key={item.id}>
                {plain(item.incident_type, 32)} · {label(item.status)} ·{" "}
                {plain(item.role, 32)}
                {item.is_fixture ? (
                  <>
                    {" "}
                    <Fixture />
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        )}
        {detail.service_roles && detail.service_roles.length > 0 ? (
          <ul aria-label="Dienstrollen">
            {detail.service_roles.map((role) => (
              <li key={role.id}>
                Dienst: {plain(role.service_kind, 24)} · {plain(role.label, 60)}{" "}
                · {label(role.status)}
                {role.in_force ? "" : " (nicht in Kraft)"}
                {role.is_fixture ? (
                  <>
                    {" "}
                    <Fixture />
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        ) : null}
      </section>
      {detail.connections.funding_evidence === "NONE" ? (
        <div className="ck-banner" data-tone="warn" role="note">
          <strong>Keine Funding-Belege in der Wallet-Datenbank.</strong>
          <span>
            Das ist fehlender Beleg, nicht der Beleg, dass es keinen Geldgeber
            gibt.{" "}
            {detail.connections.note
              ? apiNote(detail.connections.note, 200)
              : null}
          </span>
        </div>
      ) : null}
      {detail.evidence.length > 0 ? (
        <Details
          summary={`Belege zu dieser Wallet (${detail.evidence.length})`}
        >
          <ul>
            {detail.evidence.map((item) => (
              <li key={item.id}>
                {plain(item.type, 32)} · Qualität {plain(item.quality, 16)} ·{" "}
                {label(item.finality)} · {text(VERIFICATION, item.verification)}
                {item.provider ? ` · ${plain(item.provider, 24)}` : ""}
                {item.is_fixture ? (
                  <>
                    {" "}
                    <Fixture />
                  </>
                ) : null}
              </li>
            ))}
          </ul>
          {detail.evidence_truncated ? (
            <p className="ck-note">Gekürzt: mehr Belege als gezeigt.</p>
          ) : null}
        </Details>
      ) : null}
    </div>
  );
}

// --- funding ----------------------------------------------------------------------

const FIRST_FUNDING: Record<string, string> = {
  EARLIEST_LISTED_FUNDING: "Früheste gelistete Einzahlung",
  NOT_IN_FIRST_TRANSACTION: "Nicht in der ersten gelisteten Transaktion",
  FIRST_TRANSACTION_EVIDENCE_WITHDRAWN:
    "Beleg der ersten Transaktion zurückgezogen",
  UNKNOWN: "Unbekannt",
};

function EdgeRows({
  edges,
  caption,
}: {
  edges: FundingEdge[];
  caption: string;
}) {
  if (edges.length === 0)
    return (
      <p className="ck-note">
        {caption}: keine Kante in der Wallet-Datenbank (fehlender Beleg, nicht
        „keine“).
      </p>
    );
  return (
    <Table
      caption={caption}
      head={[
        { text: "Zeit" },
        { text: "Gegenpartei" },
        { text: "Beziehung" },
        { text: "Betrag (roh)", numeric: true },
        { text: "Signatur" },
        { text: "Finalität" },
        { text: "Beleg" },
      ]}
    >
      {edges.map((edge, index) => {
        const proof = edgeProof(edge);
        return (
          <tr key={`${edge.signature ?? "ohne"}-${edge.counterparty}-${index}`}>
            <td>
              {edge.occurred_at
                ? when(edge.occurred_at)
                : `Slot ${num(edge.slot)}`}
            </td>
            <td>
              <Address value={edge.counterparty} />
              {edge.counterparty_service ? (
                <>
                  {" "}
                  <Tag evidence="context">Dienst-Wallet</Tag>
                </>
              ) : null}
              {edge.counterparty_risk &&
              edge.counterparty_risk !== "UNKNOWN" ? (
                <>
                  {" "}
                  <Tag evidence="context">
                    markiert: {text(RISKS, edge.counterparty_risk)}
                  </Tag>
                </>
              ) : null}
            </td>
            <td>{relationLabel(edge.relation)}</td>
            <td className="ck-num">
              {edge.amount_raw ? plain(edge.amount_raw, 40) : "–"}
              {edge.asset ? ` ${plain(edge.asset, 12)}` : ""}
            </td>
            <td className="ck-mono">
              {edge.signature ? short(plain(edge.signature, 96)) : "keine"}
            </td>
            <td>{label(edge.finality)}</td>
            <td>
              <Tag evidence={proof.evidence}>{proof.text}</Tag>
            </td>
          </tr>
        );
      })}
    </Table>
  );
}

function FundingView({ address }: { address: string }) {
  const polled = useRead<WalletFunding>(`wallets/${address}/funding`);
  return (
    <section aria-label="Funding-Historie" style={{ display: "grid", gap: 12 }}>
      <h3>Funding-Historie</h3>
      <Read polled={polled} what="Funding-Historie">
        {(funding) => <FundingBody funding={funding} />}
      </Read>
    </section>
  );
}

function FundingBody({ funding }: { funding: WalletFunding }) {
  const point = funding.checkpoint;
  const state = coverage(point ? point.coverage : "ANALYSIS_PENDING");
  const flagged = funding.timeline.some(
    (edge) => edge.counterparty_risk && edge.counterparty_risk !== "UNKNOWN",
  );
  const fixture =
    point?.is_fixture === true || funding.timeline.some((e) => e.is_fixture);
  const first = funding.first_listed_funding;
  return (
    <>
      <p>
        <Tag evidence={state.evidence}>{state.text}</Tag>{" "}
        {point ? (
          <span className="ck-note">
            ({plain(point.coverage, 32)}) analysiert {when(point.analysed_at)}
          </span>
        ) : null}
        {fixture ? (
          <>
            {" "}
            <Tag evidence="excluded">Synthetische Fixture-Daten</Tag>
          </>
        ) : null}
      </p>
      <Facts
        items={[
          [
            "Erste gelistete Finanzierung",
            first.status === "EARLIEST_LISTED_FUNDING" && first.funder ? (
              <>
                {FIRST_FUNDING.EARLIEST_LISTED_FUNDING} von{" "}
                <Address value={first.funder} />
                {first.signature ? (
                  <>
                    {" "}
                    · Signatur <Address value={first.signature} />
                  </>
                ) : null}
              </>
            ) : (
              <Tag evidence="missing">
                {FIRST_FUNDING[first.status] ?? plain(first.status, 40)}
              </Tag>
            ),
          ],
          [
            "Ursprüngliche Finanzierung",
            <>
              <Tag evidence="missing">Nicht verifiziert</Tag>{" "}
              <span className="ck-note">
                Grund: {apiNote(funding.original_funding.reason, 120)}
              </span>
            </>,
          ],
          ["Einzahlungen bei Nullsaldo", num(funding.zero_balance_deposits)],
        ]}
      />
      <p className="ck-note">
        Die früheste gelistete Einzahlung ist nicht zwingend die ursprüngliche
        Finanzierung: eine RPC-Historie belegt nie das ganze Leben einer Wallet.
      </p>
      {funding.unknown_reasons.length > 0 ? (
        <div>
          <h3>Gründe für „Unbekannt“</h3>
          <ul aria-label="Gründe für Unbekannt">
            {funding.unknown_reasons.map((reason) => (
              <li key={reason}>{apiNote(reason, 200)}</li>
            ))}
          </ul>
        </div>
      ) : null}
      {flagged ? (
        <p className="ck-banner" data-tone="warn" role="note">
          Eine Verbindung zu einer markierten Wallet ist eine Beziehung, kein
          Betrugsbeweis.
        </p>
      ) : null}
      {funding.timeline.length === 0 ? (
        <Empty>
          <strong>Keine Funding-Kante in der Wallet-Datenbank.</strong>
          Fehlender Beleg ist nicht „kein Geldgeber“.
        </Empty>
      ) : (
        <>
          <EdgeRows edges={funding.incoming} caption="Eingehende Kanten" />
          <EdgeRows edges={funding.outgoing} caption="Ausgehende Kanten" />
        </>
      )}
      {funding.truncated ? (
        <p className="ck-note">Gekürzt: mehr Kanten als gezeigt.</p>
      ) : null}
      {funding.withdrawn_edges > 0 ? (
        <p className="ck-note">
          {num(funding.withdrawn_edges)} Kante(n) zurückgezogen (widersprochene
          oder zurückgenommene Belege).
        </p>
      ) : null}
      <p className="ck-note">{apiNote(funding.note)}</p>
      {point ? (
        <Details summary="Technische Zahlen der Historie">
          <Facts
            items={[
              ["Profil", plain(point.profile, 24)],
              ["Schritt (Hop)", num(point.hop)],
              [
                "Anfang der Historie erreicht",
                point.reached_start ? "ja" : "nein",
              ],
              ["Gelistete Signaturen", num(point.signatures_seen)],
              ["Abgerufene Transaktionen", num(point.transactions_fetched)],
              ["Cache-Treffer", num(point.cache_hits)],
              ["Nicht dekodiert", num(point.pending_transactions)],
              ["Lücken", num(point.gaps)],
              ["Anfragen", num(point.requests)],
              ["Reservierte Credits", num(point.credits_reserved)],
              ["Erwartete Credits", num(point.credits_expected)],
            ]}
          />
        </Details>
      ) : null}
    </>
  );
}

// --- analysis --------------------------------------------------------------------

function AnalysisPanel({ analysis }: { analysis: Polled<WalletAnalysis> }) {
  return (
    <Panel title="Funding-Analyse" id="wallet-analysis">
      <Read polled={analysis} what="Funding-Analyse">
        {(data) =>
          data.available === false ? (
            <Empty>
              <strong>Funding-Analyse nicht eingerichtet.</strong>{" "}
              {apiNote(data.reason, 160)}
            </Empty>
          ) : (
            <AnalysisBody data={data} />
          )
        }
      </Read>
    </Panel>
  );
}

function AnalysisBody({ data }: { data: WalletAnalysis }) {
  const counts = coverageCounts(data);
  const real = data.provider_spend.real;
  const fixture = data.provider_spend.fixture;
  const queued = Object.values(data.queue).reduce((a, b) => a + b, 0);
  return (
    <>
      <Figures>
        <Figure
          value={num(counts.analysed)}
          label="Belegt: vollständig analysiert"
          evidence="measured"
          hint={`von ${num(counts.eligible)} Erstellern (alle Läufe)`}
        />
        <Figure
          value={num(counts.partial)}
          label="Teilweise abgedeckt"
          evidence="pending"
          hint="Historie nur zum Teil gelesen; nicht als Analyse gezählt"
        />
        <Figure
          value={num(counts.unknown)}
          label="Unbekannt: nicht analysiert"
          evidence="missing"
          hint="noch keine Historie gelesen"
        />
      </Figures>
      <Breakdown
        caption="Ersteller nach Abdeckung der Funding-Analyse"
        parts={[
          {
            key: "analysed",
            value: counts.analysed,
            evidence: "measured",
            text: "Belegt",
          },
          {
            key: "partial",
            value: counts.partial,
            evidence: "pending",
            text: "Teilweise abgedeckt",
          },
          {
            key: "unknown",
            value: counts.unknown,
            evidence: "missing",
            text: "Unbekannt",
          },
        ]}
      />
      {counts.attempted !== null ? (
        <p>
          Versucht: <strong>{num(counts.attempted)}</strong>, davon gestoppt:{" "}
          <strong>{num(counts.stopped)}</strong>. Ein gestoppter Abruf zählt als
          Versuch, nie als Analyse.
        </p>
      ) : null}
      {data.progress ? (
        <p className="ck-note">{apiNote(data.progress.note, 480)}</p>
      ) : null}
      {fixture || data.fixture?.analysed ? (
        <p className="ck-banner" data-tone="warn" role="note">
          <Fixture /> Synthetische Läufe: {num(fixture?.requests ?? 0)}{" "}
          simulierte Anfragen, nie an einen Provider gesendet;{" "}
          {num(data.fixture?.analysed ?? 0)} synthetische Wallets analysiert,
          nicht als Abdeckung gezählt.
        </p>
      ) : null}
      <Details summary="Technische Zahlen der Analyse">
        <Facts
          items={[
            ["Ersteller (berechtigt)", num(counts.eligible)],
            ...(data.progress
              ? ([
                  ["Ausgewählt", num(data.progress.selected)],
                  ["Versucht", num(data.progress.attempted)],
                  ["Vollständig analysiert", num(data.progress.analysed)],
                  [
                    "davon leere Historie",
                    num(data.progress.analysed_empty_history),
                  ],
                  [
                    "Teilweise abgedeckt",
                    num(data.progress.partially_analysed),
                  ],
                  ["Gestoppt", num(data.progress.stopped)],
                  ["Nicht analysiert", num(data.progress.pending)],
                  ["Nicht lesbar", num(data.progress.unavailable)],
                  ["Budget erschöpft", num(data.progress.budget_exhausted)],
                ] as [string, ReactNode][])
              : []),
          ]}
        />
        {data.addresses ? (
          <>
            <h3>Alle analysierten Adressen</h3>
            <Facts
              items={[
                ["Versucht", num(data.addresses.attempted)],
                ["Vollständig analysiert", num(data.addresses.analysed)],
                ["Teilweise abgedeckt", num(data.addresses.partially_analysed)],
                ["Verfolgte Geldgeber", num(data.addresses.funders_followed)],
              ]}
            />
          </>
        ) : null}
        <h3>Historien nach Abdeckung</h3>
        <ul aria-label="Historien nach Abdeckung">
          {Object.entries(data.coverage).map(([code, count]) => {
            const state = coverage(code);
            return (
              <li key={code}>
                <Tag evidence={state.evidence}>{state.text}</Tag>{" "}
                <strong>{num(count)}</strong>{" "}
                <span className="ck-mono">{plain(code, 32)}</span>
              </li>
            );
          })}
        </ul>
        <h3>Beziehungen und offene Arbeit</h3>
        <Facts
          items={[
            ["Belegte Funding-Kanten", num(data.funding_edges.real)],
            ["Fixture-Kanten (synthetisch)", num(data.funding_edges.fixture)],
            ["Bekannte Geldgeber", num(data.known_funders)],
            ["Ausgehende Transfers", num(data.outgoing_transfers)],
            ["Gemeinsame Geldgeber", num(data.shared_funding_sources.count)],
            ["Wiederholte Ersteller", num(data.repeat_creators)],
            ["Dienst-Wallets", num(data.service_wallets)],
            ["Wartende Wallets", num(data.open_work.queued)],
            [
              "Nicht dekodierte Transaktionen",
              num(data.open_work.pending_transactions),
            ],
            ["Historien mit Lücken", num(data.open_work.partial_histories)],
          ]}
        />
        <p className="ck-note">
          {apiNote(data.shared_funding_sources.note, 200)}
        </p>
        <h3>Provider-Nutzung (echt)</h3>
        <Facts
          items={[
            ["Anfragen", num(real?.requests ?? 0)],
            ["Erwartete Credits", num(real?.expected_credits ?? 0)],
            ["Reservierte Credits", num(real?.reserved_credits ?? 0)],
            ["Bestätigte Abrechnung", label(plain(data.billed_credits, 24))],
            ["Transaktionen im Cache", num(data.transactions_cached)],
            ["Abgerufen", num(data.transactions_fetched)],
            ["Cache-Treffer", num(data.cache_hits)],
          ]}
        />
        <p className="ck-note">{apiNote(data.billed_note, 200)}</p>
        {data.budget_ledger && !data.budget_ledger.connected ? (
          <p className="ck-note">
            Budget-Ledger nicht angebunden. Grund:{" "}
            {apiNote(data.budget_ledger.reason, 200)}
          </p>
        ) : null}
        <p className="ck-note">{apiNote(data.note)}</p>
      </Details>
      <Details summary={`Analyse-Läufe (${data.runs.length})`}>
        {data.runs.length === 0 ? (
          <p className="ck-note">
            Noch kein Analyse-Lauf: jeder Ersteller ist Unbekannt (nicht
            analysiert).
          </p>
        ) : (
          <ul aria-label="Analyse-Läufe">
            {data.runs.map((run) => (
              <li key={run.run_id}>
                {when(run.started_at)} · {plain(run.profile, 24)} ·{" "}
                {text(RUN_STATUS, run.status)}
                {run.stop_reason ? ` · ${plain(run.stop_reason, 60)}` : ""}
                {run.summary && Object.keys(run.summary).length > 0
                  ? ` · ${germanRunCounts(run.summary)}`
                  : ""}
                {run.is_fixture ? (
                  <>
                    {" "}
                    · <Fixture />
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </Details>
      {data.cost_model && data.cost_model.length > 0 ? (
        <Details summary="Kostenmodell der Analyse">
          <Table
            caption="Kostenmodell der Analyse"
            head={[
              { text: "Wallets", numeric: true },
              { text: "Profil" },
              { text: "Erwartete Credits", numeric: true },
              { text: "Reserviert (erwartet)", numeric: true },
              { text: "Hartes Maximum", numeric: true },
              { text: "Passt in Tagesanteil" },
            ]}
          >
            {data.cost_model.map((row) => (
              <tr key={`${row.profile}-${row.wallets_requested}`}>
                <td className="ck-num">{num(row.wallets_requested)}</td>
                <td>{plain(row.profile, 24)}</td>
                <td className="ck-num">
                  {num(row.expected_credits.if_signatures_bill_1)} bis{" "}
                  {num(row.expected_credits.if_signatures_bill_10)}
                </td>
                <td className="ck-num">{num(row.reserved_credits_expected)}</td>
                <td className="ck-num">
                  {num(row.hard_maximum.reserved_credits)}
                </td>
                <td>{row.fits_wallet_intel_day_share ? "ja" : "nein"}</td>
              </tr>
            ))}
          </Table>
          <p className="ck-note">
            Erwartete Credits als Spanne: je nachdem, ob eine Signaturliste 1
            oder 10 Credits kostet. Reservierte Credits sind eine Obergrenze,
            keine Abrechnung. Nur Modell, keine Freigabe.
          </p>
        </Details>
      ) : null}
      <Details summary={`Warteschlange der Analyse (${num(queued)})`}>
        <QueueView />
      </Details>
    </>
  );
}

function QueueView() {
  const [offset, setOffset] = useState(0);
  const queue = useRead<AnalysisQueuePage>(analysisQueuePath(offset));
  return (
    <Read polled={queue} what="Warteschlange">
      {(data) =>
        data.items.length === 0 ? (
          <p className="ck-note">Die Warteschlange ist leer.</p>
        ) : (
          <>
            <Table
              caption="Warteschlange der Analyse"
              head={[
                { text: "Adresse" },
                { text: "Priorität", numeric: true },
                { text: "Gründe" },
                { text: "Zustand" },
              ]}
            >
              {data.items.map((item) => (
                <tr key={`${item.batch_id}-${item.address}`}>
                  <td>
                    <Address value={item.address} />
                  </td>
                  <td className="ck-num">{num(item.priority)}</td>
                  <td>
                    {item.reasons.map((reason) => plain(reason, 32)).join(", ")}
                  </td>
                  <td>
                    {text(QUEUE_STATE, item.state)}
                    {item.note ? ` · ${plain(item.note, 60)}` : ""}
                  </td>
                </tr>
              ))}
            </Table>
            <div className="ck-toolbar">
              <button
                type="button"
                className="ck-button"
                disabled={offset === 0}
                onClick={() => setOffset((value) => Math.max(0, value - PAGE))}
              >
                Warteschlange: zurück
              </button>
              <button
                type="button"
                className="ck-button"
                disabled={offset + data.limit >= data.total}
                onClick={() => setOffset((value) => value + PAGE)}
              >
                Warteschlange: weiter
              </button>
              <span className="ck-note">
                {num(data.offset + 1)} bis{" "}
                {num(data.offset + data.items.length)} von {num(data.total)}
              </span>
            </div>
          </>
        )
      }
    </Read>
  );
}
