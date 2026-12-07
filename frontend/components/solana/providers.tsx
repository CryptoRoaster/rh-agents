import { StatusBadge } from "@/components/console/ui";
import {
  budgetsByProvider,
  creditLabel,
  formatBytes,
  originLabel,
  originTone,
  usage,
  type BudgetRow,
  type Period,
  type SolanaStatus,
} from "@/lib/solana";

const PERIODS: Period[] = ["DAY", "MONTH", "RUN"];

function BudgetMeter({
  label,
  used,
  limit,
  format,
}: {
  label: string;
  used: number;
  limit: number | null;
  format?: (value: number | null | undefined) => string;
}) {
  if (limit === null)
    return (
      <div className="solana-meter" aria-label={`${label}: no limit`}>
        <span>{label}</span>
        <div className="solana-meter-track" />
        <small>
          {format ? format(used) : used.toLocaleString("en-US")} · no cap
        </small>
      </div>
    );
  const { share } = usage(used, limit);
  const shown = format
    ? `${format(used)} / ${format(limit)}`
    : `${used.toLocaleString("en-US")} / ${limit.toLocaleString("en-US")}`;
  const tone =
    limit === 0
      ? "slate"
      : share === null
        ? "slate"
        : share >= 0.9
          ? "red"
          : share >= 0.6
            ? "orange"
            : "green";
  return (
    <div className="solana-meter" aria-label={`${label}: ${shown}`}>
      <span>{label}</span>
      <div className="solana-meter-track">
        <div
          className={`solana-meter-fill tone-${tone}`}
          style={{
            width: share === null ? "0%" : `${Math.round(share * 100)}%`,
          }}
        />
      </div>
      <small>
        {limit === 0 ? `${shown} (free: no credits allowed)` : shown}
      </small>
    </div>
  );
}

function PeriodBlock({
  row,
  period,
}: {
  row: BudgetRow | undefined;
  period: Period;
}) {
  if (!row)
    return (
      <div className="solana-budget-period">
        <h5>{period}</h5>
        <span className="scout-muted">no spend recorded</span>
      </div>
    );
  return (
    <div
      className="solana-budget-period"
      aria-label={`${row.provider} ${period} budget`}
    >
      <h5>
        {period} <span className="scout-muted">{row.period_start}</span>
      </h5>
      {row.exhausted ? (
        <StatusBadge tone="red">EXHAUSTED: {row.exhausted}</StatusBadge>
      ) : null}
      <BudgetMeter
        label="Credits"
        used={row.credits_used}
        limit={row.credits_limit}
      />
      {row.requests || row.requests_limit ? (
        <BudgetMeter
          label="Requests"
          used={row.requests}
          limit={row.requests_limit}
        />
      ) : null}
      {row.ws_messages || row.ws_messages_limit ? (
        <BudgetMeter
          label="WS messages"
          used={row.ws_messages}
          limit={row.ws_messages_limit}
        />
      ) : null}
      {row.ws_bytes || row.ws_bytes_limit ? (
        <BudgetMeter
          label="WS data"
          used={row.ws_bytes}
          limit={row.ws_bytes_limit}
          format={formatBytes}
        />
      ) : null}
      {row.reconnects || row.reconnects_limit ? (
        <BudgetMeter
          label="Reconnects"
          used={row.reconnects}
          limit={row.reconnects_limit}
        />
      ) : null}
      {row.provider === "HELIUS_FREE" ? (
        <small aria-label={`${row.provider} ${period} credits`}>
          {creditLabel(row.credits)}
        </small>
      ) : null}
      {Object.keys(row.by_method).length ? (
        <small className="scout-muted">
          {Object.entries(row.by_method)
            .map(([method, count]) => `${method} × ${count}`)
            .join(" · ")}
        </small>
      ) : null}
    </div>
  );
}

function Counts({
  title,
  counts,
}: {
  title: string;
  counts: Record<string, number> | undefined;
}) {
  const entries = Object.entries(counts ?? {});
  return (
    <div className="solana-counts">
      <h5>{title}</h5>
      {entries.length === 0 ? (
        <span className="scout-muted">none</span>
      ) : (
        <ul>
          {entries.map(([name, count]) => (
            <li key={name}>
              <span>{name}</span> <strong>{count}</strong>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// Providers, their day/month/run budgets, the enrichment queue and data
// quality. Read-only: nothing here starts, buys or changes anything.
export function ProvidersPanel({ status }: { status: SolanaStatus }) {
  const providers = status.providers;
  const run = status.discovery_run;
  const origin = status.data_origin;
  const outcomes = Object.values(status.outcomes).reduce<
    Record<string, number>
  >((sum, perWindow) => {
    for (const [name, count] of Object.entries(perWindow))
      sum[name] = (sum[name] ?? 0) + count;
    return sum;
  }, {});
  return (
    <section
      className="panel solana-providers"
      aria-label="Providers and budgets"
    >
      <header className="solana-providers-head">
        <h2>Providers &amp; budgets</h2>
        <StatusBadge tone={originTone(origin)}>
          {originLabel(origin)}
        </StatusBadge>
        {status.schema_version !== undefined ? (
          <span className="scout-muted">schema v{status.schema_version}</span>
        ) : null}
      </header>
      {providers === undefined || !providers.available ? (
        <p className="scout-note">
          Provider budgets are not available for this database
          {providers && !providers.available ? ` (${providers.reason})` : ""}:
          it was written before the cost-optimised discovery existed. Its own
          run budget is shown above.
        </p>
      ) : (
        <>
          <div className="solana-provider-cards">
            <div
              className="solana-provider-card"
              aria-label="Discovery provider"
            >
              <h4>
                Discovery · {providers.discovery.provider ?? "NONE"}{" "}
                {providers.discovery.provider === "PUMPPORTAL_FREE" ? (
                  <StatusBadge tone="green">0 EUR</StatusBadge>
                ) : null}
              </h4>
              <p className="scout-note">
                {providers.discovery.methods.length
                  ? `${providers.discovery.methods.join(" + ")} · stated commitment ${providers.discovery.stated_commitment ?? "UNKNOWN"}`
                  : "No PumpPortal discovery in the latest run"}{" "}
                · {providers.discovery.claims_total} claims (
                {providers.discovery.claims_last_hour} last hour).{" "}
                {providers.discovery.note}
              </p>
            </div>
            <div
              className="solana-provider-card"
              aria-label="Enrichment provider"
            >
              <h4>
                Enrichment · {providers.enrichment.provider}{" "}
                {run?.helius_paused ? (
                  <StatusBadge tone="red">
                    PAUSED: {run.helius_paused}
                  </StatusBadge>
                ) : (
                  <StatusBadge tone="green">selective</StatusBadge>
                )}
              </h4>
              <p className="scout-note">
                {providers.enrichment.reads_total} account reads. Free discovery
                continues when this budget is exhausted; nothing is bought or
                switched.
              </p>
            </div>
          </div>
          <div className="solana-budget-grid">
            {Object.entries(budgetsByProvider(providers.budgets)).map(
              ([provider, periods]) => (
                <div key={provider} className="solana-budget-provider">
                  <h4>{provider}</h4>
                  <div className="solana-budget-periods">
                    {PERIODS.map((period) => (
                      <PeriodBlock
                        key={period}
                        period={period}
                        row={periods[period]}
                      />
                    ))}
                  </div>
                </div>
              ),
            )}
            {providers.budgets.length === 0 ? (
              <p className="scout-muted">No provider spend recorded yet.</p>
            ) : null}
          </div>
          <div className="solana-count-grid">
            <Counts
              title="Enrichment reads"
              counts={providers.enrichment.by_kind_status}
            />
            <Counts
              title="Claims by kind"
              counts={providers.discovery.by_kind}
            />
          </div>
        </>
      )}
      <div className="solana-count-grid">
        <Counts title="Finality" counts={status.finality_counts} />
        <Counts
          title="5D: launches by known dimensions"
          counts={status.score_completeness?.launches_by_known_dimensions}
        />
        <Counts title="Outcome status (all windows)" counts={outcomes} />
      </div>
      <p className="scout-note">
        {status.outcomes_derived
          ? `${status.outcomes_derived} overdue windows are shown as INCOMPLETE_OBSERVATION (derived: no observer ran at their due time; nothing measured, nothing invented). `
          : ""}
        {status.score_completeness?.note ?? ""}
      </p>
      {run && run.gaps.length ? (
        <div className="solana-gaps" aria-label="Discovery gaps">
          <h5>Discovery gaps ({run.gaps.length})</h5>
          <ul>
            {run.gaps.map((gap) => (
              <li key={gap.started_at}>
                {gap.started_at.slice(11, 19)} → {gap.ended_at.slice(11, 19)} ·{" "}
                {gap.reason}
              </li>
            ))}
          </ul>
          {run.coverage_note ? (
            <p className="scout-note">{run.coverage_note}</p>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}
