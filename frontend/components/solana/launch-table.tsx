import { StatusBadge } from "@/components/console/ui";
import {
  DIMENSIONS,
  PHASES,
  QUALITIES,
  bandTone,
  dimensionMap,
  formatAge,
  formatSol,
  completenessLabel,
  qualityTone,
  shortKey,
  type Launch,
  type Phase,
  type Quality,
  type SortKey,
} from "@/lib/solana";

export function LaunchFilters({
  sort,
  phase,
  quality,
  onSort,
  onPhase,
  onQuality,
}: {
  sort: SortKey;
  phase: Phase | null;
  quality: Quality | null;
  onSort: (value: SortKey) => void;
  onPhase: (value: Phase | null) => void;
  onQuality: (value: Quality | null) => void;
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
            <th>Liquidity</th>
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
                  aria-label={`Open launch ${launch.symbol ?? launch.id}`}
                  onClick={(event) => {
                    event.stopPropagation();
                    onSelect(launch.id);
                  }}
                >
                  <strong>{launch.symbol ?? "UNKNOWN"}</strong>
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
              <td>{formatSol(launch.liquidity?.sol)}</td>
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
