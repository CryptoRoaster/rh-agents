import { useState } from "react";
import { StatusBadge } from "@/components/console/ui";
import {
  isSolanaAddress,
  launchModeTone,
  riskTone,
  shortKey,
  untrustedText,
  walletsPath,
  type WalletDetail,
  type WalletFunding,
  type WalletGraph,
  type WalletPage,
  type WalletSummary,
} from "@/lib/solana";
import { Empty, Failed, Loading } from "@/components/scout/states";
import { usePoll } from "./use-poll";
import { WalletAnalysisOverview, WalletFundingView } from "./wallet-analysis";

function Tally({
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
              <span>{untrustedText(name, 48)}</span> <strong>{count}</strong>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

// A bounded star view of the evidenced relations around one wallet (≤ 24
// nodes). Nothing is drawn that the memory does not hold; synthetic fixture
// edges are labelled as such.
function GraphView({ graph }: { graph: WalletGraph }) {
  const nodes = graph.nodes.slice(0, 24);
  if (graph.truncation_reasons.includes("TIMEOUT")) {
    return (
      <p className="scout-note" role="note">
        The relation query timed out: nothing can be said from this result.
      </p>
    );
  }
  if (graph.edges.length === 0) {
    return (
      <p className="scout-note" role="note">
        No evidenced relation in the memory for this wallet. This is missing
        evidence (transfers were never read), not evidence of no funding.
      </p>
    );
  }
  const others = nodes.filter((node) => node.address !== graph.root);
  const position = new Map<string, { x: number; y: number }>();
  position.set(graph.root, { x: 160, y: 110 });
  others.forEach((node, index) => {
    const angle = (2 * Math.PI * index) / Math.max(others.length, 1);
    const radius = node.depth === 1 ? 70 : 100;
    position.set(node.address, {
      x: 160 + radius * Math.cos(angle),
      y: 110 + radius * Math.sin(angle),
    });
  });
  const fixture = graph.edges.some((edge) => edge.is_fixture);
  return (
    <figure aria-label="Wallet relation graph">
      {fixture ? (
        <StatusBadge tone="purple">SYNTHETIC FIXTURE GRAPH</StatusBadge>
      ) : null}
      <svg viewBox="0 0 320 220" width="320" height="220" role="img">
        <title>Evidenced relations, at most two hops</title>
        {graph.edges.map((edge) => {
          const from = position.get(edge.source);
          const to = position.get(edge.target);
          if (!from || !to) return null;
          return (
            <line
              key={edge.id}
              x1={from.x}
              y1={from.y}
              x2={to.x}
              y2={to.y}
              stroke={edge.is_fixture ? "#9a7bd1" : "#5b8def"}
              strokeDasharray={edge.is_fixture ? "4 3" : undefined}
            />
          );
        })}
        {nodes.map((node) => {
          const at = position.get(node.address);
          if (!at) return null;
          return (
            <g key={node.address}>
              <circle
                cx={at.x}
                cy={at.y}
                r={node.address === graph.root ? 7 : 5}
                fill={node.service ? "#9aa4b2" : "#2f6fd6"}
              />
              <text x={at.x + 8} y={at.y + 3} fontSize="8">
                {shortKey(node.address)}
                {node.service ? " (service)" : ""}
              </text>
            </g>
          );
        })}
      </svg>
      <figcaption className="scout-muted">
        {graph.edges.length} edges · {graph.nodes.length} nodes
        {graph.truncated
          ? ` · truncated (${graph.truncation_reasons.join(", ")})`
          : ""}
      </figcaption>
    </figure>
  );
}

function WalletDetailView({
  detail,
  graph,
  graphError,
  funding,
  fundingError,
}: {
  detail: WalletDetail;
  graph: WalletGraph | null;
  graphError: string | null;
  funding: WalletFunding | null;
  fundingError: string | null;
}) {
  return (
    <div aria-label="Wallet detail">
      <p>
        <code>{untrustedText(detail.address, 44)}</code>{" "}
        <StatusBadge tone="slate">{detail.address_kind}</StatusBadge>{" "}
        <StatusBadge tone={riskTone(detail.reputation.current)}>
          {detail.reputation.current}
        </StatusBadge>
      </p>
      <p className="scout-note">{detail.reputation.note}</p>
      {detail.analysis_note ? (
        <p className="scout-note">{detail.analysis_note}</p>
      ) : null}
      <h4>Roles</h4>
      <ul>
        {detail.roles.slice(0, 20).map((role, index) => (
          <li key={`${role.role}-${index}`}>
            {role.role} · {role.verification}
            {role.launch_mint ? ` · ${shortKey(role.launch_mint)}` : ""}
          </li>
        ))}
      </ul>
      <h4>Creator history</h4>
      {detail.launches.length === 0 ? (
        <Empty>No launch attributed to this wallet.</Empty>
      ) : (
        <div className="table-scroll scout-table">
          <table aria-label="Creator history">
            <thead>
              <tr>
                <th>Mint</th>
                <th>Relation</th>
                <th>Creator status</th>
                <th>Mode</th>
                <th>Price q.</th>
                <th>Comparable windows</th>
              </tr>
            </thead>
            <tbody>
              {detail.launches.map((launch) => (
                <tr key={launch.mint}>
                  <td>
                    <code>{shortKey(launch.mint)}</code>
                  </td>
                  <td>
                    {launch.relation === "ONCHAIN_CREATOR"
                      ? "on-chain creator"
                      : launch.relation === "ONCHAIN_CREATOR_FIELD_DISPUTED"
                        ? "on-chain creator field, disputed by other reads"
                        : "provider-claimed signer"}
                  </td>
                  <td>{launch.creator_status}</td>
                  <td>
                    <StatusBadge tone={launchModeTone(launch.launch_mode)}>
                      {launch.launch_mode}
                    </StatusBadge>
                  </td>
                  <td>{launch.price_quality}</td>
                  <td>
                    {launch.outcomes.filter((item) => item.comparable).length}/
                    {launch.outcomes.length}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <h4>Evidence ({detail.evidence.length})</h4>
      <ul>
        {detail.evidence.slice(0, 12).map((item) => (
          <li key={item.id}>
            {item.type} · {item.quality} · {item.finality} · {item.verification}
            {item.provider ? ` · ${untrustedText(item.provider, 24)}` : ""}
            {item.is_fixture ? " · FIXTURE" : ""}
          </li>
        ))}
      </ul>
      <h4>Assessment history</h4>
      {detail.reputation.history.length === 0 ? (
        <Empty>Never assessed: UNKNOWN, which is not risk-free.</Empty>
      ) : (
        <ul>
          {detail.reputation.history.map((item) => (
            <li key={item.id}>
              {item.kind} · {item.level} · confidence {item.confidence} ·{" "}
              {untrustedText(item.rationale, 120)}
            </li>
          ))}
        </ul>
      )}
      <h4>Incidents</h4>
      {detail.incidents.length === 0 ? (
        <Empty>No documented incident involves this wallet.</Empty>
      ) : (
        <ul>
          {detail.incidents.map((item) => (
            <li key={item.id}>
              {item.incident_type} · {item.status} · {item.role}
            </li>
          ))}
        </ul>
      )}
      {detail.service_roles && detail.service_roles.length > 0 ? (
        <>
          <h4>Service roles</h4>
          <ul aria-label="Service roles">
            {detail.service_roles.map((role) => (
              <li key={role.id}>
                {role.service_kind} · {untrustedText(role.label, 60)} ·{" "}
                {role.status}
                {role.in_force ? "" : " (not in force)"} · {role.origin}
                {role.is_fixture ? " · FIXTURE" : ""}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {fundingError !== null ? (
        <Failed what="Funding history" message={fundingError} />
      ) : funding ? (
        <WalletFundingView funding={funding} />
      ) : null}
      <h4>Connections</h4>
      {detail.connections.funding_evidence === "NONE" ? (
        <p className="scout-note" role="note">
          Funding evidence: NONE. {detail.connections.note}
        </p>
      ) : null}
      {graphError !== null ? (
        <Failed what="Relation graph" message={graphError} />
      ) : graph ? (
        <GraphView graph={graph} />
      ) : null}
    </div>
  );
}

// Wallet intelligence: the offline wallet memory (creator history, evidence,
// reputation history, incidents, evidenced relations). Read-only: no control
// here assesses, labels, trades or approves anything.
export function WalletIntelligencePanel({
  interval,
  version,
}: {
  interval: number | null;
  version: number;
}) {
  const [offset, setOffset] = useState(0);
  const [creatorsOnly, setCreatorsOnly] = useState(true);
  const [selected, setSelected] = useState<string | null>(null);
  const slow = interval === null ? null : 30_000;
  const summary = usePoll<WalletSummary>("wallets/summary", slow, version);
  const available = summary.state === "ready" && summary.data.available;
  const page = usePoll<WalletPage>(
    available ? walletsPath(creatorsOnly, offset) : null,
    slow,
    version,
  );
  const safe = selected !== null && isSolanaAddress(selected) ? selected : null;
  const detail = usePoll<WalletDetail>(
    safe ? `wallets/${safe}` : null,
    slow,
    version,
  );
  const graph = usePoll<WalletGraph>(
    safe ? `wallets/${safe}/graph?depth=1` : null,
    slow,
    version,
  );
  const funding = usePoll<WalletFunding>(
    safe ? `wallets/${safe}/funding` : null,
    slow,
    version,
  );
  const data = summary.state === "ready" ? summary.data : null;
  return (
    <section
      className="panel solana-providers"
      aria-label="Wallet intelligence"
    >
      <header className="solana-providers-head">
        <h2>Wallet intelligence</h2>
        {data?.rules_version ? (
          <span className="scout-muted">rules {data.rules_version}</span>
        ) : null}
      </header>
      {summary.state === "loading" ? <Loading what="Wallet memory" /> : null}
      {summary.state === "error" ? (
        <Failed what="Wallet memory" message={summary.message} />
      ) : null}
      {data && !data.available ? (
        <p className="scout-note">
          Wallet memory not configured: {untrustedText(data.reason, 120)}
        </p>
      ) : null}
      {data && data.available ? (
        <>
          <div className="solana-count-grid">
            <Tally title="Wallets by kind" counts={data.wallets?.by_kind} />
            <Tally
              title="Creators"
              counts={{
                "verified on chain": data.creators?.verified_onchain ?? 0,
                "creator field is a PDA":
                  data.creators?.creator_field_is_pda ?? 0,
                "provider claim only": data.creators?.provider_claim_only ?? 0,
                "repeat (verified)": data.creators?.repeat_verified ?? 0,
              }}
            />
            <Tally title="Risk levels" counts={data.risk_levels} />
            <Tally
              title="Incidents (documented)"
              counts={data.incidents?.by_status}
            />
            <Tally
              title="External labels (unverified)"
              counts={data.external_labels?.by_label}
            />
            <Tally
              title="Evidence by quality"
              counts={data.evidence?.by_quality}
            />
            <Tally
              title="Funding edges"
              counts={{
                real: data.funding_edges?.real ?? 0,
                "fixture (synthetic)": data.funding_edges?.fixture ?? 0,
              }}
            />
            <Tally title="Launch modes" counts={data.launches?.by_mode} />
          </div>
          <p className="scout-note">{data.risk_note}</p>
          <h4>Missing evidence</h4>
          <ul aria-label="Missing evidence">
            {(data.missing_evidence ?? []).map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
          <WalletAnalysisOverview interval={interval} version={version} />
          <div className="solana-filters">
            <label>
              <input
                type="checkbox"
                checked={creatorsOnly}
                onChange={(e) => {
                  setCreatorsOnly(e.target.checked);
                  setOffset(0);
                }}
              />{" "}
              Creators only
            </label>
            <button
              type="button"
              className="scout-refresh"
              disabled={offset === 0}
              onClick={() => setOffset((value) => Math.max(0, value - 25))}
            >
              Previous
            </button>
            <button
              type="button"
              className="scout-refresh"
              disabled={!(page.state === "ready" && page.data.has_more)}
              onClick={() => setOffset((value) => value + 25)}
            >
              Next
            </button>
          </div>
          {page.state === "ready" ? (
            <div className="table-scroll scout-table">
              <table aria-label="Wallets">
                <thead>
                  <tr>
                    <th>Address</th>
                    <th>Kind</th>
                    <th>On-chain launches</th>
                    <th>Claimed launches</th>
                    <th>Risk</th>
                  </tr>
                </thead>
                <tbody>
                  {page.data.items.map((row) => (
                    <tr
                      key={row.address}
                      aria-selected={row.address === selected}
                      onClick={() => setSelected(row.address)}
                    >
                      <td>
                        <button
                          type="button"
                          className="link-button"
                          onClick={() => setSelected(row.address)}
                        >
                          {shortKey(row.address)}
                        </button>
                      </td>
                      <td>{row.address_kind}</td>
                      <td>{row.creator_launches}</td>
                      <td>{row.claimed_launches}</td>
                      <td>
                        <StatusBadge tone={riskTone(row.risk_level)}>
                          {row.risk_level}
                        </StatusBadge>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : page.state === "error" ? (
            <Failed what="Wallets" message={page.message} />
          ) : (
            <Loading what="Wallets" />
          )}
          {safe === null ? null : detail.state === "ready" ? (
            <WalletDetailView
              detail={detail.data}
              graph={graph.state === "ready" ? graph.data : null}
              graphError={graph.state === "error" ? graph.message : null}
              funding={funding.state === "ready" ? funding.data : null}
              fundingError={funding.state === "error" ? funding.message : null}
            />
          ) : detail.state === "error" ? (
            <Failed what="Wallet" message={detail.message} />
          ) : (
            <Loading what="Wallet" />
          )}
        </>
      ) : null}
    </section>
  );
}
