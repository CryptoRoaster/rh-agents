import { StatusBadge } from "@/components/console/ui";
import {
  DIMENSIONS,
  LAUNCH_MODES,
  PHASES,
  PRICE_QUALITIES,
  QUALITIES,
  bandTone,
  launchModeTone,
  priceQualityTone,
  untrustedText,
  dimensionMap,
  formatAge,
  formatSol,
  completenessLabel,
  qualityTone,
  shortKey,
  type Launch,
  type LaunchMode,
  type Phase,
  type PriceQuality,
  type Quality,
  type SortKey,
} from "@/lib/solana";

export function LaunchFilters({
  sort,
  phase,
  quality,
  launchMode = null,
  priceQuality = null,
  onSort,
  onPhase,
  onQuality,
  onLaunchMode = () => undefined,
  onPriceQuality = () => undefined,
}: {
  sort: SortKey;
  phase: Phase | null;
  quality: Quality | null;
  launchMode?: LaunchMode | null;
  priceQuality?: PriceQuality | null;
  onSort: (value: SortKey) => void;
  onPhase: (value: Phase | null) => void;
  onQuality: (value: Quality | null) => void;
  onLaunchMode?: (value: LaunchMode | null) => void;
  onPriceQuality?: (value: PriceQuality | null) => void;
}) {
  return (
    <div className="solana-filters">
      <label>
        Sort
        <select
          value={sort}
          onChange={(e) => onSort(e.target.value as SortKey)}
        >
          <option value="age">Newest first</option>
          <option value="score">Highest score</option>
        </select>
      </label>
      <label>
        Phase
        <select
          value={phase ?? ""}
          onChange={(e) => onPhase((e.target.value || null) as Phase | null)}
        >
          <option value="">All phases</option>
          {PHASES.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
      </label>
      <label>
        Data quality
        <select
          value={quality ?? ""}
          onChange={(e) =>
            onQuality((e.target.value || null) as Quality | null)
          }
        >
          <option value="">All qualities</option>
          {QUALITIES.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
      </label>
      <label>
        Mode
        <select
          value={launchMode ?? ""}
          onChange={(e) =>
            onLaunchMode((e.target.value || null) as LaunchMode | null)
          }
        >
          <option value="">All modes</option>
          {LAUNCH_MODES.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
      </label>
      <label>
        Price quality
        <select
          value={priceQuality ?? ""}
          onChange={(e) =>
            onPriceQuality((e.target.value || null) as PriceQuality | null)
          }
        >
          <option value="">All price qualities</option>
          {PRICE_QUALITIES.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
      </label>
    </div>
  );
}

function Bands({ launch }: { launch: Launch }) {
  const map = dimensionMap(launch.score);
  return (
    <span className="solana-bands">
      {DIMENSIONS.map((dimension) => {
        const item = map[dimension];
        return (
          <span
            key={dimension}
            className={`solana-band tone-${bandTone(item?.band ?? null)}`}
            title={`${dimension}: ${item?.band ?? "UNKNOWN"} — ${item?.reason ?? "not scored"}`}
          >
            {dimension.slice(0, 1)}
            {item?.band ? item.band.slice(0, 1) : "?"}
          </span>
        );
      })}
    </span>
  );
}

export function LaunchTable({
  launches,
  selected,
  onSelect,
}: {
  launches: Launch[];
  selected: string | null;
  onSelect: (id: string) => void;
}) {
  return (
    <div className="table-scroll scout-table">
      <table>
        <thead>
          <tr>
            <th>Token</th>
            <th>Mint</th>
            <th>Age</th>
            <th>Platform</th>
            <th>Phase</th>
            <th>Mode</th>
            <th>Price q.</th>
            <th>Real liquidity</th>
            <th>FDV</th>
            <th>Score</th>
            <th>G L S W P</th>
            <th>5D known</th>
            <th>Basis</th>
            <th>Quality</th>
            <th>Unknown</th>
          </tr>
        </thead>
        <tbody>
          {launches.map((launch) => (
            <tr
              key={launch.id}
              className={selected === launch.id ? "selected" : undefined}
              onClick={() => onSelect(launch.id)}
            >
              <td>
                <button
                  type="button"
                  className="scout-link"
                  aria-label={`Open launch ${launch.symbol === null ? launch.id : untrustedText(launch.symbol, 16)}`}
                  onClick={(event) => {
                    event.stopPropagation();
                    onSelect(launch.id);
                  }}
                >
                  <strong>{untrustedText(launch.symbol, 16)}</strong>
                </button>
                {launch.is_fixture ? (
                  <StatusBadge tone="purple">FIXTURE</StatusBadge>
                ) : null}
              </td>
              <td className="scout-mono" title={launch.mint ?? "UNKNOWN"}>
                {shortKey(launch.mint)}
              </td>
              <td title={`basis ${launch.age_basis}`}>
                {formatAge(launch.age_seconds)}
              </td>
              <td>{launch.source}</td>
              <td>{launch.phase}</td>
              <td title={launch.data_quality?.mode_basis ?? "not reported"}>
                <StatusBadge tone={launchModeTone(launch.launch_mode)}>
                  {launch.launch_mode ?? "UNKNOWN"}
                </StatusBadge>
              </td>
              <td title={(launch.data_quality?.price_reasons ?? []).join(", ")}>
                <StatusBadge tone={priceQualityTone(launch.price_quality)}>
                  {launch.price_quality ?? "UNKNOWN"}
                </StatusBadge>
              </td>
              <td
                title={`${launch.liquidity_quality ?? "UNKNOWN"}: real reserves only, never virtual`}
              >
                {formatSol(launch.liquidity?.sol)}
              </td>
              <td>{formatSol(launch.fdv?.sol)}</td>
              <td>
                <strong>{launch.score?.total ?? "—"}</strong>{" "}
                <small className="scout-muted">
                  {launch.score?.priority ?? "UNSCORED"}
                </small>
              </td>
              <td>
                <Bands launch={launch} />
              </td>
              <td
                title={
                  launch.dimension_completeness
                    ? `unknown: ${launch.dimension_completeness.unknown.join(", ") || "none"}`
                    : "UNKNOWN"
                }
              >
                {completenessLabel(launch.dimension_completeness)}
              </td>
              <td>
                {launch.discovery_basis === "PROVIDER_CLAIM" ? (
                  <StatusBadge
                    tone={launch.verified_on_chain ? "cyan" : "orange"}
                  >
                    {launch.verified_on_chain
                      ? "CLAIM · READ"
                      : "CLAIM · UNVERIFIED"}
                  </StatusBadge>
                ) : (
                  <span className="scout-muted">on-chain</span>
                )}
              </td>
              <td>
                <StatusBadge tone={qualityTone(launch.evidence_quality)}>
                  {launch.evidence_quality}
                </StatusBadge>
              </td>
              <td title={launch.unknown_fields.join(", ")}>
                {launch.unknown_fields.length}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
