import { useState } from "react";
import { StatusBadge } from "@/components/console/ui";
import {
  analysisQueuePath,
  analysisRunCounts,
  coverageTone,
  riskTone,
  shortKey,
  untrustedText,
  type AnalysisQueuePage,
  type FundingEdge,
  type WalletAnalysis,
  type WalletFunding,
} from "@/lib/solana";
import { Empty, Failed, Loading } from "@/components/scout/states";
import { usePoll } from "./use-poll";

function Figures({
  title,
  rows,
}: {
  title: string;
  rows: [string, number | string][];
}) {
  return (
    <div className="solana-counts">
      <h5>{title}</h5>
      <ul>
        {rows.map(([name, value]) => (
          <li key={name}>
            <span>{untrustedText(name, 48)}</span> <strong>{value}</strong>
          </li>
        ))}
      </ul>
    </div>
  );
}

function sum(values: Record<string, number> | undefined): number {
  return Object.values(values ?? {}).reduce((total, item) => total + item, 0);
}

// Progress, coverage, cost and open work of the incremental wallet analysis.
// Read-only: nothing here starts, approves or pays for an analysis.
export function WalletAnalysisOverview({
  interval,
  version,
}: {
  interval: number | null;
  version: number;
}) {
  const [offset, setOffset] = useState(0);
  const slow = interval === null ? null : 30_000;
  const analysis = usePoll<WalletAnalysis>("wallets/analysis", slow, version);
  const ready = analysis.state === "ready" && analysis.data.available !== false;
  const queue = usePoll<AnalysisQueuePage>(
    ready ? analysisQueuePath(offset) : null,
    slow,
    version,
  );
  if (analysis.state === "loading") return <Loading what="Wallet analysis" />;
  if (analysis.state === "error")
    return <Failed what="Wallet analysis" message={analysis.message} />;
  const data = analysis.data;
  if (data.available === false) return null;
  const real = data.provider_spend.real;
  const fixture = data.provider_spend.fixture;
  return (
    <div aria-label="Wallet analysis">
      <h3>Funding analysis</h3>
      <div className="solana-count-grid">
        <Figures
          title="Progress"
          rows={
            data.progress
              ? [
                  ["eligible creators", data.eligible_creators],
                  ["selected", data.progress.selected],
                  ["attempted", data.progress.attempted],
                  ["analysed (complete history)", data.progress.analysed],
                  [
                    "of which empty history",
                    data.progress.analysed_empty_history,
                  ],
                  ["partially analysed", data.progress.partially_analysed],
                  ["stopped", data.progress.stopped],
                  ["pending (no history read)", data.progress.pending],
                ]
              : [
                  ["eligible creators", data.eligible_creators],
                  ["analysed", data.analysed_eligible],
                  ["not analysed", data.not_analysed],
                  ["partially analysed", data.partially_analysed],
                ]
          }
        />
        {data.addresses ? (
          <Figures
            title="All analysed addresses"
            rows={[
              ["attempted", data.addresses.attempted],
              ["analysed (complete history)", data.addresses.analysed],
              ["partially analysed", data.addresses.partially_analysed],
              ["followed funders", data.addresses.funders_followed],
            ]}
          />
        ) : null}
        <Figures
          title="History coverage"
          rows={Object.entries(data.coverage)}
        />
        <Figures
          title="Funding relations"
          rows={[
            ["real funding edges", data.funding_edges.real],
            ["fixture edges (synthetic)", data.funding_edges.fixture],
            ["known funders", data.known_funders],
            ["outgoing transfers", data.outgoing_transfers],
            ["shared funding sources", data.shared_funding_sources.count],
            ["repeat creators", data.repeat_creators],
            ["service wallets", data.service_wallets],
          ]}
        />
        <Figures
          title="Open work"
          rows={[
            ["queued wallets", data.open_work.queued],
            ["transactions not decoded", data.open_work.pending_transactions],
            ["histories with gaps", data.open_work.partial_histories],
          ]}
        />
        <Figures
          title="Provider use (real)"
          rows={[
            ["requests", real?.requests ?? 0],
            ["expected credits", real?.expected_credits ?? 0],
            ["reserved credits", real?.reserved_credits ?? 0],
            ["confirmed billing", data.billed_credits],
          ]}
        />
        <Figures
          title="Cache"
          rows={[
            ["transactions cached", data.transactions_cached],
            ["fetched", data.transactions_fetched],
            ["cache hits", data.cache_hits],
          ]}
        />
      </div>
      {fixture || data.fixture?.analysed ? (
        <p className="scout-note">
          <StatusBadge tone="purple">FIXTURE</StatusBadge> synthetic runs:{" "}
          {fixture?.requests ?? 0} simulated requests, never sent to a provider;{" "}
          {data.fixture?.analysed ?? 0} synthetic wallets analysed, not counted
          as coverage.
        </p>
      ) : null}
      {data.progress ? (
        <p className="scout-note">{untrustedText(data.progress.note, 480)}</p>
      ) : null}
      <p className="scout-note">{untrustedText(data.billed_note, 200)}</p>
      <p className="scout-note">
        {untrustedText(data.shared_funding_sources.note, 160)}
      </p>
      {data.budget_ledger && !data.budget_ledger.connected ? (
        <p className="scout-muted">
          Budget ledger: {untrustedText(data.budget_ledger.reason, 160)}
        </p>
      ) : null}
      <h4>Analysis runs</h4>
      {data.runs.length === 0 ? (
        <Empty>No analysis has run: every creator is ANALYSIS_PENDING.</Empty>
      ) : (
        <ul aria-label="Analysis runs">
          {data.runs.map((run) => (
            <li key={run.run_id}>
              {run.started_at ?? "?"} · {run.profile} · {run.status}
              {run.stop_reason
                ? ` · ${untrustedText(run.stop_reason, 60)}`
                : ""}
              {run.summary && Object.keys(run.summary).length > 0
                ? ` · ${analysisRunCounts(run.summary)}`
                : ""}
              {run.is_fixture ? " · FIXTURE" : ""}
            </li>
          ))}
        </ul>
      )}
      {data.cost_model && data.cost_model.length > 0 ? (
        <div className="table-scroll scout-table">
          <table aria-label="Analysis cost model">
            <thead>
              <tr>
                <th>Wallets</th>
                <th>Profile</th>
                <th>Expected credits</th>
                <th>Reserved (expected)</th>
                <th>Hard maximum</th>
                <th>Fits daily share</th>
              </tr>
            </thead>
            <tbody>
              {data.cost_model.map((row) => (
                <tr key={row.wallets_requested}>
                  <td>{row.wallets_requested}</td>
                  <td>{row.profile}</td>
                  <td>
                    {row.expected_credits.if_signatures_bill_1}–
                    {row.expected_credits.if_signatures_bill_10}
                  </td>
                  <td>{row.reserved_credits_expected}</td>
                  <td>{row.hard_maximum.reserved_credits}</td>
                  <td>{row.fits_wallet_intel_day_share ? "yes" : "no"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      <h4>Analysis queue ({sum(data.queue)})</h4>
      {queue.state === "ready" ? (
        queue.data.items.length === 0 ? (
          <Empty>The queue is empty.</Empty>
        ) : (
          <>
            <div className="table-scroll scout-table">
              <table aria-label="Analysis queue">
                <thead>
                  <tr>
                    <th>Address</th>
                    <th>Priority</th>
                    <th>Reasons</th>
                    <th>State</th>
                  </tr>
                </thead>
                <tbody>
                  {queue.data.items.map((item) => (
                    <tr key={`${item.batch_id}-${item.address}`}>
                      <td>
                        <code>{shortKey(item.address)}</code>
                      </td>
                      <td>{item.priority}</td>
                      <td>
                        {item.reasons
                          .map((reason) => untrustedText(reason, 24))
                          .join(", ")}
                      </td>
                      <td>
                        {item.state}
                        {item.note ? ` · ${untrustedText(item.note, 60)}` : ""}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="solana-filters">
              <button
                type="button"
                className="scout-refresh"
                disabled={offset === 0}
                onClick={() => setOffset((value) => Math.max(0, value - 25))}
              >
                Queue: previous page
              </button>
              <button
                type="button"
                className="scout-refresh"
                disabled={offset + queue.data.limit >= queue.data.total}
                onClick={() => setOffset((value) => value + 25)}
              >
                Queue: next page
              </button>
            </div>
          </>
        )
      ) : queue.state === "error" ? (
        <Failed what="Analysis queue" message={queue.message} />
      ) : null}
    </div>
  );
}

function Counterparty({ edge }: { edge: FundingEdge }) {
  return (
    <>
      <code>{shortKey(edge.counterparty)}</code>
      {edge.counterparty_service ? (
        <>
          {" "}
          <StatusBadge tone="slate">service</StatusBadge>
        </>
      ) : null}
      {edge.counterparty_risk ? (
        <>
          {" "}
          <StatusBadge tone={riskTone(edge.counterparty_risk)}>
            flagged: {edge.counterparty_risk}
          </StatusBadge>
        </>
      ) : null}
    </>
  );
}

// One wallet's evidenced funding history: a timeline of incoming and outgoing
// value edges with their transaction proofs, the history coverage and every
// reason something is UNKNOWN.
export function WalletFundingView({ funding }: { funding: WalletFunding }) {
  const point = funding.checkpoint;
  const flagged = funding.timeline.some((edge) => edge.counterparty_risk);
  const fixture =
    funding.checkpoint?.is_fixture === true ||
    funding.timeline.some((edge) => edge.is_fixture);
  return (
    <div aria-label="Funding history">
      <h4>Funding history</h4>
      <p>
        {point ? (
          <>
            <StatusBadge tone={coverageTone(point.coverage)}>
              {point.coverage}
            </StatusBadge>{" "}
            analysed {point.analysed_at ?? "?"} · profile {point.profile} ·{" "}
            {point.signatures_seen} signatures listed ·{" "}
            {point.transactions_fetched} fetched · {point.cache_hits} cache hits
            · {point.pending_transactions} not decoded · {point.gaps} gap(s)
          </>
        ) : (
          <StatusBadge tone="slate">ANALYSIS_PENDING</StatusBadge>
        )}
        {fixture ? (
          <>
            {" "}
            <StatusBadge tone="purple">SYNTHETIC FIXTURE DATA</StatusBadge>
          </>
        ) : null}
      </p>
      <p>
        First funding:{" "}
        {funding.first_listed_funding.status === "EARLIEST_LISTED_FUNDING" &&
        funding.first_listed_funding.funder ? (
          <>
            <code>{shortKey(funding.first_listed_funding.funder)}</code>{" "}
            <StatusBadge tone="blue">EARLIEST_LISTED_FUNDING</StatusBadge>
          </>
        ) : (
          <strong>{funding.first_listed_funding.status}</strong>
        )}{" "}
        · original funding{" "}
        <StatusBadge tone="slate">
          {funding.original_funding.status}
        </StatusBadge>{" "}
        · {funding.zero_balance_deposits} deposit(s) at a zero balance
      </p>
      {funding.unknown_reasons.length > 0 ? (
        <ul aria-label="Unknown reasons">
          {funding.unknown_reasons.map((reason) => (
            <li key={reason}>{untrustedText(reason, 160)}</li>
          ))}
        </ul>
      ) : null}
      {flagged ? (
        <p className="scout-note" role="note">
          A connection to a flagged wallet is a relation, not proof of fraud.
        </p>
      ) : null}
      {funding.timeline.length === 0 ? (
        <Empty>No funding edge in the memory for this wallet.</Empty>
      ) : (
        <div className="table-scroll scout-table">
          <table aria-label="Funding timeline">
            <thead>
              <tr>
                <th>Time</th>
                <th>Direction</th>
                <th>Counterparty</th>
                <th>Relation</th>
                <th>Amount (raw)</th>
                <th>Proof</th>
                <th>Quality</th>
              </tr>
            </thead>
            <tbody>
              {funding.timeline.map((edge, index) => (
                <tr
                  key={`${edge.signature ?? "none"}-${edge.direction}-${index}`}
                >
                  <td>{edge.occurred_at ?? `slot ${edge.slot ?? "?"}`}</td>
                  <td>{edge.direction === "incoming" ? "in" : "out"}</td>
                  <td>
                    <Counterparty edge={edge} />
                  </td>
                  <td>
                    {edge.relation}
                    {edge.is_fixture ? " · FIXTURE" : ""}
                  </td>
                  <td>{edge.amount_raw ?? "–"}</td>
                  <td>
                    {edge.signature ? (
                      <code>{shortKey(edge.signature)}</code>
                    ) : (
                      "–"
                    )}{" "}
                    {edge.finality}
                  </td>
                  <td>{edge.evidence_quality}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {funding.truncated ? (
        <p className="scout-muted">Truncated: more edges than shown.</p>
      ) : null}
      {funding.withdrawn_edges > 0 ? (
        <p className="scout-muted">
          {funding.withdrawn_edges} edge(s) withdrawn (contradicted or retracted
          evidence).
        </p>
      ) : null}
      <p className="scout-note">{untrustedText(funding.note, 200)}</p>
    </div>
  );
}
