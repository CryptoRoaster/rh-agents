import { StatusBadge } from "@/components/console/ui";
import {
  bandTone,
  completenessLabel,
  formatAge,
  formatMs,
  formatRatio,
  formatSol,
  formatWindow,
  launchModeTone,
  priceQualityTone,
  qualityTone,
  untrustedText,
  type LaunchDetail,
} from "@/lib/solana";
import { ScoreRadar } from "./radar";

export function LaunchDetailView({ launch }: { launch: LaunchDetail }) {
  const score = launch.score;
  return (
    <div
      className="scout-detail"
      aria-label={`Launch ${launch.symbol === null ? launch.id : untrustedText(launch.symbol, 16)}`}
    >
      <header>
        <h3>
          {untrustedText(launch.name)} ({untrustedText(launch.symbol, 16)})
        </h3>
        <StatusBadge tone={launchModeTone(launch.launch_mode)}>
          {launch.launch_mode ?? "MODE UNKNOWN"}
        </StatusBadge>
        {launch.is_fixture ? (
          <StatusBadge tone="purple">FIXTURE</StatusBadge>
        ) : null}
        <StatusBadge tone={qualityTone(launch.evidence_quality)}>
          {launch.evidence_quality}
        </StatusBadge>
      </header>
      <p className="scout-note">
        Safety: <strong>{launch.safety.status}</strong> · trade path{" "}
        <strong>{launch.safety.trade_path}</strong>.{" "}
        {launch.safety.notes.join(" ")}
      </p>
      <div className="solana-score-block">
        <ScoreRadar score={score} />
        <div>
          <p>
            Total <strong>{score?.total ?? "—"}</strong> ·{" "}
            {score?.priority ?? "UNSCORED"} · completeness{" "}
            {score ? `${Math.round(Number(score.coverage) * 100)}%` : "UNKNOWN"}{" "}
            · freshness {score ? formatAge(score.freshness_seconds) : "UNKNOWN"}
          </p>
          <ul className="solana-dimensions">
            {(score?.dimensions ?? []).map((item) => (
              <li key={item.dimension}>
                <StatusBadge tone={bandTone(item.band)}>
                  {item.dimension} {item.band ?? "UNKNOWN"}
                </StatusBadge>{" "}
                <span className="scout-muted">{item.reason}</span>
              </li>
            ))}
          </ul>
          {score && score.quality_reasons.length ? (
            <p className="scout-note">
              Quality: {score.quality_reasons.join(", ")}
            </p>
          ) : null}
        </div>
      </div>
      <dl className="scout-facts">
        <dt>Mint</dt>
        <dd className="scout-mono">{launch.mint ?? "UNKNOWN"}</dd>
        <dt>Curve</dt>
        <dd className="scout-mono">{launch.curve_account}</dd>
        <dt>Platform · phase</dt>
        <dd>
          {launch.source} · {launch.phase}
        </dd>
        <dt>Created</dt>
        <dd>
          {launch.created_at ?? "UNKNOWN"} (
          {launch.created_at_basis ?? "no basis"})
        </dd>
        <dt>Discovered</dt>
        <dd>
          {launch.discovered_at} · latency{" "}
          {formatMs(launch.detection_latency_ms)}
        </dd>
        <dt>Price</dt>
        <dd>
          {launch.price
            ? `${launch.price.quote_per_base_unit} quote units / token unit`
            : "UNKNOWN"}
          {launch.price && launch.price.sol_per_token === null
            ? " (per-token SOL price UNKNOWN: decimals not evidenced)"
            : ""}
        </dd>
        <dt>Price quality</dt>
        <dd>
          <StatusBadge tone={priceQualityTone(launch.price_quality)}>
            {launch.price_quality ?? "UNKNOWN"}
          </StatusBadge>{" "}
          {(launch.data_quality?.price_reasons ?? []).join(", ")} · computed
          from the curve; executable price not assessed (no quote simulated)
        </dd>
        <dt>Liquidity</dt>
        <dd>
          {formatSol(launch.liquidity?.sol)} ·{" "}
          {launch.liquidity_quality ?? "UNKNOWN"}{" "}
          {(launch.data_quality?.liquidity_reasons ?? []).join(", ")}
        </dd>
        <dt>Reserves</dt>
        <dd className="scout-mono" aria-label="Curve reserves">
          {launch.data_quality?.reserves
            ? `real quote ${launch.data_quality.reserves.real_quote_raw ?? "UNKNOWN"} · real token ${launch.data_quality.reserves.real_token_raw ?? "UNKNOWN"} · virtual quote ${launch.data_quality.reserves.virtual_quote_raw ?? "UNKNOWN"} · virtual token ${launch.data_quality.reserves.virtual_token_raw ?? "UNKNOWN"} (virtual: curve parameters, never exit liquidity) · slot ${launch.data_quality.reserves.evidence_slot ?? "UNKNOWN"}`
            : "UNKNOWN: no decoded curve read"}
        </dd>
        <dt>Mode basis</dt>
        <dd>{launch.data_quality?.mode_basis ?? "not reported"}</dd>
        <dt>FDV</dt>
        <dd>
          {formatSol(launch.fdv?.sol)}{" "}
          {launch.fdv ? `(${launch.fdv.basis})` : ""}
        </dd>
        <dt>Discovery basis</dt>
        <dd>
          {launch.discovery_basis === "PROVIDER_CLAIM"
            ? `Provider claim (PumpPortal, processed) · ${launch.verified_on_chain ? "accounts read on chain" : "NOT verified on chain"}`
            : (launch.discovery_basis ?? "UNKNOWN")}
        </dd>
        <dt>5D completeness</dt>
        <dd>
          {completenessLabel(launch.dimension_completeness)}
          {launch.dimension_completeness?.unknown.length
            ? ` · unknown: ${launch.dimension_completeness.unknown.join(", ")}`
            : ""}
        </dd>
        <dt>Finality</dt>
        <dd>{launch.finality}</dd>
        <dt>Unknown fields</dt>
        <dd>{launch.unknown_fields.join(", ") || "none"}</dd>
        <dt>Flags</dt>
        <dd>{launch.flags.join(", ") || "none"}</dd>
        <dt>First signature</dt>
        <dd className="scout-mono">
          {String(launch.evidence.first_signature ?? "")}
        </dd>
      </dl>
      <h4>Score history ({launch.timeline.length})</h4>
      <ol className="solana-history">
        {launch.timeline.slice(-12).map((point, index) => (
          <li key={`${point.scored_at}-${index}`}>
            <span>{point.scored_at?.slice(11, 19) ?? "?"}</span>
            <strong>{point.total ?? "—"}</strong>
            <span className="scout-muted">{point.priority}</span>
            <span className="scout-muted">{point.evidence_quality ?? ""}</span>
          </li>
        ))}
      </ol>
      <h4>Outcomes</h4>
      <p className="scout-note">{launch.outcome_note}</p>
      <div className="table-scroll scout-table">
        <table>
          <thead>
            <tr>
              <th>Window</th>
              <th>Status</th>
              <th>Change</th>
              <th>Max rise</th>
              <th>Max drawdown</th>
              <th>Trades</th>
              <th>Score</th>
              <th>Comparable</th>
              <th>Basis</th>
            </tr>
          </thead>
          <tbody>
            {launch.outcomes.map((item) => (
              <tr key={item.window_seconds}>
                <td>{formatWindow(item.window_seconds)}</td>
                <td>
                  {item.status}
                  {item.derived ? (
                    <>
                      {" "}
                      <StatusBadge tone="orange">derived</StatusBadge>
                    </>
                  ) : null}
                  {item.overdue && !item.derived ? (
                    <>
                      {" "}
                      <StatusBadge tone="slate">overdue</StatusBadge>
                    </>
                  ) : null}
                </td>
                <td>{formatRatio(item.measurement?.price_change)}</td>
                <td>{formatRatio(item.measurement?.max_rise)}</td>
                <td>{formatRatio(item.measurement?.max_drawdown)}</td>
                <td>
                  {item.measurement
                    ? (item.measurement.trades ?? "not observed")
                    : "—"}
                </td>
                <td>
                  {item.measurement
                    ? `${item.measurement.score_start ?? "?"} → ${item.measurement.score_end ?? "?"}`
                    : "—"}
                </td>
                <td title={(item.quality?.exclusion_reasons ?? []).join(", ")}>
                  {item.quality ? (
                    <StatusBadge
                      tone={item.quality.comparable ? "green" : "slate"}
                    >
                      {item.quality.comparable
                        ? "yes"
                        : `no · ${item.quality.price_evidence}`}
                    </StatusBadge>
                  ) : (
                    "—"
                  )}
                </td>
                <td className="scout-muted">
                  {item.derived
                    ? (item.derived_reasons ?? []).join(", ")
                    : (item.measurement?.reasons ?? []).join(", ")}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <h4>On-chain enrichment</h4>
      {!launch.enrichment ? (
        <p className="scout-muted">Not reported by this API.</p>
      ) : !launch.enrichment.available ? (
        <p className="scout-muted">
          Not available for this database ({launch.enrichment.reason}).
        </p>
      ) : Object.keys(launch.enrichment.latest).length === 0 ? (
        <p className="scout-muted">
          No account read yet (selective: not every launch is read).
        </p>
      ) : (
        <dl className="scout-facts">
          {Object.entries(launch.enrichment.latest).map(([kind, read]) => (
            <div key={kind} className="solana-enrichment">
              <dt>
                {kind} · {read.status}
                {read.sampled ? " · sampled" : ""}
              </dt>
              <dd className="scout-mono">
                slot {read.slot ?? "UNKNOWN"} ·{" "}
                {read.read_at?.slice(11, 19) ?? "?"} ·{" "}
                {Object.entries(read.facts)
                  .filter(([, value]) => value !== null && value !== "")
                  .map(
                    ([name, value]) =>
                      `${name}=${Array.isArray(value) ? value.join("|") || "none" : String(value)}`,
                  )
                  .join(" · ")}
              </dd>
            </div>
          ))}
        </dl>
      )}
      <h4>Recent trades ({launch.trades.count})</h4>
      <ul className="solana-trades">
        {launch.trades.recent.slice(0, 10).map((trade) => (
          <li key={`${trade.signature}-${trade.base_raw}`}>
            <StatusBadge tone={trade.side === "BUY" ? "green" : "red"}>
              {trade.side}
            </StatusBadge>{" "}
            {trade.quote_raw
              ? formatSol(String(Number(trade.quote_raw) / 1e9))
              : "UNKNOWN"}{" "}
            · {trade.occurred_at?.slice(11, 19) ?? "time UNKNOWN"}
          </li>
        ))}
      </ul>
    </div>
  );
}
