import { radarGeometry, type LaunchScore } from "@/lib/solana";

// Five axes, one per score dimension. Known dimensions are plotted at their band
// (0 / 50 / 100); UNKNOWN axes are dashed and carry no point, so a missing value
// is never drawn as zero.
export function ScoreRadar({
  score,
  size = 150,
}: {
  score: LaunchScore | null;
  size?: number;
}) {
  const radius = size / 2 - 26;
  const { axes, points } = radarGeometry(score, radius);
  const center = size / 2;
  const polygon = points
    .map((p) => `${center + p.x},${center + p.y}`)
    .join(" ");
  return (
    <svg
      className="solana-radar"
      width={size}
      height={size}
      viewBox={`0 0 ${size} ${size}`}
      role="img"
      aria-label={`5D score radar: ${axes
        .map((a) => `${a.dimension} ${a.known ? "known" : "UNKNOWN"}`)
        .join(", ")}`}
    >
      {[0.5, 1].map((ring) => (
        <polygon
          key={ring}
          className="solana-radar-ring"
          points={axes
            .map((a) => `${center + a.x * ring},${center + a.y * ring}`)
            .join(" ")}
        />
      ))}
      {axes.map((axis) => (
        <g key={axis.dimension}>
          <line
            x1={center}
            y1={center}
            x2={center + axis.x}
            y2={center + axis.y}
            className={
              axis.known ? "solana-radar-axis" : "solana-radar-axis unknown"
            }
          />
          <text
            x={center + axis.x * 1.22}
            y={center + axis.y * 1.22}
            textAnchor="middle"
            dominantBaseline="middle"
            className={axis.known ? "" : "unknown"}
          >
            {axis.dimension}
            {axis.known ? "" : "?"}
          </text>
        </g>
      ))}
      {points.length >= 3 ? (
        <polygon className="solana-radar-shape" points={polygon} />
      ) : null}
      {points.map((p) => (
        <circle
          key={p.dimension}
          className="solana-radar-point"
          cx={center + p.x}
          cy={center + p.y}
          r={3}
        />
      ))}
    </svg>
  );
}
