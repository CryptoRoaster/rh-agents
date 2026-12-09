import { Radio, ShieldAlert, Unplug } from "lucide-react";
import { StatusBadge } from "@/components/console/ui";
import {
  formatBytes,
  formatMs,
  modeLabel,
  modeTone,
  usage,
  type DisplayMode,
  type SolanaStatus,
} from "@/lib/solana";

function Kpi({
  label,
  value,
  detail,
}: {
  label: string;
  value: string;
  detail?: string;
}) {
  return (
    <div className="scout-kpi">
      <span>{label}</span>
      <strong>{value}</strong>
      {detail ? <small>{detail}</small> : null}
    </div>
  );
}

function Meter({
  label,
  used,
  limit,
  format,
}: {
  label: string;
  used: number | null | undefined;
  limit: number | null | undefined;
  format?: (value: number | null | undefined) => string;
}) {
  const { label: text, share } = usage(used, limit);
  const shown = format ? `${format(used)} / ${format(limit)}` : text;
  const tone =
    share === null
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
      <small>{share === null ? "UNKNOWN" : shown}</small>
    </div>
  );
}

// The banner names what the data is. FIXTURE data is never shown as live, and a
// live run without a fresh heartbeat on a subscribed socket is DISCONNECTED.
export function ModeBanner({
  mode,
  reason,
}: {
  mode: DisplayMode;
  reason: string | null;
}) {
  const Icon =
    mode === "LIVE_OBSERVE" ? Radio : mode === "FIXTURE" ? ShieldAlert : Unplug;
  return (
    <div
      className={`solana-mode solana-mode-${mode.toLowerCase()}`}
      role="status"
      aria-label={`Data mode ${modeLabel(mode)}`}
    >
      <Icon size={16} />
      <strong>{modeLabel(mode)}</strong>
      <span>
        {mode === "FIXTURE"
          ? "Synthetic, labelled fixture data — never on any chain, not live."
          : mode === "LIVE_OBSERVE"
            ? "Live observation of a real provider. Read-only; nothing trades."
            : `No live connection${reason ? ` (${reason})` : ""}. Data shown is not current.`}
      </span>
    </div>
  );
}

export function StatusStrip({ status }: { status: SolanaStatus }) {
  const { discovery, budget, run } = status;
  const errors = Object.entries(status.provider_errors);
  return (
    <section className="panel scout-overview" aria-label="Observer status">
      <div className="scout-kpis">
        <Kpi
          label="WebSocket"
          value={run?.ws_state ?? "NO RUN"}
          detail={
            status.connection.connected
              ? `heartbeat ${status.connection.heartbeat_age_seconds ?? "?"}s ago`
              : (status.connection.reason ?? "disconnected")
          }
        />
        <Kpi
          label="Tokens / min"
          value={String(discovery.per_minute)}
          detail={`${discovery.per_hour} in the last hour`}
        />
        <Kpi
          label="Latency median"
          value={formatMs(discovery.latency_ms.median)}
          detail={`P90 ${formatMs(discovery.latency_ms.p90)}`}
        />
        <Kpi
          label="Latency measured"
          value={String(discovery.latency_ms.measured)}
          detail={`${discovery.latency_ms.unknown} UNKNOWN (no creation time)`}
        />
        <Kpi
          label="Launches"
          value={String(discovery.launches_total)}
          detail={`${discovery.fixture_launches} fixture`}
        />
        <Kpi
          label="Provider"
          value={run?.provider_host ?? "none"}
          detail={run ? `${run.commitment} · ${run.mode}` : undefined}
        />
      </div>
      <div className="solana-meters">
        <Meter
          label="RPC requests"
          used={budget.rpc_requests}
          limit={budget.max_rpc_requests}
        />
        <Meter
          label="HTTP attempts"
          used={budget.http_attempts}
          limit={budget.max_http_attempts}
        />
        <Meter
          label="WS messages"
          used={budget.ws_messages}
          limit={budget.max_ws_messages}
        />
        <Meter
          label="WS data"
          used={budget.ws_bytes}
          limit={budget.max_ws_bytes}
          format={formatBytes}
        />
        <Meter
          label="Reconnects"
          used={budget.reconnects}
          limit={budget.max_reconnects}
        />
      </div>
      <div className="solana-errors">
        {budget.exhausted ? (
          <StatusBadge tone="red">
            BUDGET EXHAUSTED: {budget.exhausted}
          </StatusBadge>
        ) : null}
        <span>Rate limited: {budget.rate_limited ?? "UNKNOWN"}</span>
        <span>Retries: {budget.retries ?? "UNKNOWN"}</span>
        <span>Provider errors:</span>
        {errors.length === 0 ? (
          <span className="scout-muted">none</span>
        ) : (
          errors.map(([code, count]) => (
            <StatusBadge key={code} tone="orange">
              {code} × {count}
            </StatusBadge>
          ))
        )}
        {run?.stop_reason ? (
          <StatusBadge tone={modeTone(status.connection.display_mode)}>
            stopped: {run.stop_reason}
          </StatusBadge>
        ) : null}
      </div>
    </section>
  );
}
