import { useState } from "react";
import { StatusBadge } from "@/components/console/ui";
import {
  LAUNCH_MODES,
  OUTCOME_WINDOWS,
  formatRatio,
  formatWindow,
  launchModeTone,
  outcomesPath,
  shortKey,
  untrustedText,
  type OutcomeRanking,
  type SolanaStatus,
} from "@/lib/solana";
import { Failed, Loading } from "@/components/scout/states";
import { usePoll } from "./use-poll";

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

// Data quality, refused events and provider schema findings, then the outcome
// ranking (comparable windows only) apart from every raw observation.
// Read-only: nothing here trades, approves or changes anything.
export function DataQualityPanel({
  status,
  interval,
  version,
}: {
  status: SolanaStatus;
  interval: number | null;
  version: number;
}) {
  const [windowSeconds, setWindowSeconds] = useState<number>(300);
  const quality = status.data_quality;
  const rejected = status.rejected_events;
  const schema = status.provider_schema;
  const stats = quality?.outcomes[String(windowSeconds)];
  const ranking = usePoll<OutcomeRanking>(
    quality?.available ? outcomesPath(windowSeconds) : null,
    interval,
    version,
  );
  return (
    <section
      className="panel solana-providers"
      aria-label="Price, liquidity and outcome quality"
    >
      <header className="solana-providers-head">
        <h2>Price, liquidity &amp; outcome quality</h2>
        {quality ? (
          <span className="scout-muted">rules {quality.rules_version}</span>
        ) : null}
      </header>
      {!quality ? (
        <p className="scout-note">
          Data quality is not reported by this API (older version).
        </p>
      ) : !quality.available ? (
        <p className="scout-note">
          No account reads in this database: mode, price and liquidity quality
          are UNKNOWN.
        </p>
      ) : (
        <>
          <div className="solana-count-grid">
            <Counts title="Launch mode" counts={quality.launches.by_mode} />
            <Counts
              title="Price quality"
              counts={quality.launches.price_quality}
            />
            <Counts
              title="Liquidity quality (real reserves only)"
              counts={quality.launches.liquidity_quality}
            />
          </div>
          <p className="scout-note">{quality.note}</p>
          <div className="solana-filters">
            <label>
              Outcome window
              <select
                value={windowSeconds}
                onChange={(e) => setWindowSeconds(Number(e.target.value))}
              >
                {OUTCOME_WINDOWS.map((item) => (
                  <option key={item} value={item}>
                    {formatWindow(item)}
                  </option>
                ))}
              </select>
            </label>
          </div>
          {stats ? (
            <div aria-label="Outcome statistics">
              <p className="scout-note">
                {stats.windows} windows · {stats.measured} measured ·{" "}
                <strong>{stats.comparable} comparable</strong> ·{" "}
                {stats.excluded} excluded (kept, shown below as raw)
              </p>
              <div className="table-scroll scout-table">
                <table aria-label="Outcome distribution by mode">
                  <thead>
                    <tr>
                      <th>Mode</th>
                      <th>Measured</th>
                      <th>Evidence</th>
                      <th>n</th>
                      <th>p10</th>
                      <th>Median</th>
                      <th>p90</th>
                    </tr>
                  </thead>
                  <tbody>
                    {LAUNCH_MODES.flatMap((mode) => {
                      const group = stats.by_mode[mode];
                      if (!group) return [];
                      return (
                        [
                          ["sufficient", group.sufficient_price_evidence],
                          ["insufficient", group.insufficient_price_evidence],
                        ] as const
                      ).map(([label, dist]) => (
                        <tr key={`${mode}-${label}`}>
                          <td>
                            <StatusBadge tone={launchModeTone(mode)}>
                              {mode}
                            </StatusBadge>
                          </td>
                          <td>{group.measured}</td>
                          <td>{label}</td>
                          <td>{dist.count}</td>
                          <td>{formatRatio(dist.p10)}</td>
                          <td>{formatRatio(dist.median)}</td>
                          <td>{formatRatio(dist.p90)}</td>
                        </tr>
                      ));
                    })}
                  </tbody>
                </table>
              </div>
              <Counts
                title="Exclusion reasons"
                counts={stats.exclusion_reasons}
              />
            </div>
          ) : (
            <p className="scout-muted">No window of this length recorded.</p>
          )}
          {ranking.state === "loading" ? (
            <Loading what="Outcome ranking" />
          ) : null}
          {ranking.state === "error" ? (
            <Failed what="Outcome ranking" message={ranking.message} />
          ) : null}
          {ranking.state === "ready" ? (
            <div className="solana-count-grid">
              <div aria-label="Reliable ranking">
                <h5>
                  Ranking · comparable only ({ranking.data.ranking.length})
                </h5>
                <p className="scout-muted">{ranking.data.ranking_basis}</p>
                <ol className="solana-history">
                  {ranking.data.ranking.slice(0, 10).map((item) => (
                    <li key={item.launch_id}>
                      <span>{untrustedText(item.symbol, 16)}</span>
                      <strong>{formatRatio(item.price_change)}</strong>
                      <span className="scout-muted">{shortKey(item.mint)}</span>
                    </li>
                  ))}
                </ol>
              </div>
              <div aria-label="Raw observations">
                <h5>Raw observations ({ranking.data.raw_total})</h5>
                <p className="scout-muted">
                  Every measured window, with why it is not comparable.
                </p>
                <ul className="solana-history">
                  {ranking.data.raw_observations.slice(0, 10).map((item) => (
                    <li key={item.launch_id}>
                      <span>{untrustedText(item.symbol, 16)}</span>
                      <strong>{formatRatio(item.price_change)}</strong>
                      <StatusBadge tone={launchModeTone(item.launch_mode)}>
                        {item.launch_mode}
                      </StatusBadge>
                      <span className="scout-muted">
                        {item.comparable
                          ? "comparable"
                          : item.exclusion_reasons.join(", ")}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            </div>
          ) : null}
          <p className="scout-note">
            Observed curve price change; not a realisable trading result.
          </p>
        </>
      )}
      {rejected ? (
        <div aria-label="Refused provider events">
          <h4>Refused provider events ({rejected.total})</h4>
          <p className="scout-muted">{rejected.pda_check}</p>
          <div className="solana-count-grid">
            <Counts
              title="By class"
              counts={Object.fromEntries(
                Object.entries(rejected.by_class).filter(([, n]) => n > 0),
              )}
            />
            {rejected.samples.available ? (
              <Counts
                title="Bounded samples kept"
                counts={rejected.samples.by_class}
              />
            ) : (
              <p className="scout-muted">
                No samples: {rejected.samples.reason}
              </p>
            )}
          </div>
          {rejected.causes ? (
            <p className="scout-note">Causes: {rejected.causes}</p>
          ) : null}
        </div>
      ) : null}
      {schema ? (
        <div aria-label="Provider schema">
          <h4>
            Provider schema{" "}
            {schema.schema_deviation_observed ? (
              <StatusBadge tone="orange">deviation observed</StatusBadge>
            ) : (
              <StatusBadge tone="green">as expected</StatusBadge>
            )}
          </h4>
          <p className="scout-muted">
            {schema.deviations} field deviations · {schema.field_sets} field
            sets. Unknown fields are counted, never used as facts.
          </p>
          <div className="solana-count-grid">
            {Object.entries(schema.findings)
              .filter(([finding]) => finding !== "FIELD_SET")
              .map(([finding, counts]) => (
                <Counts key={finding} title={finding} counts={counts} />
              ))}
          </div>
        </div>
      ) : null}
    </section>
  );
}
