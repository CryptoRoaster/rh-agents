"use client";
import { useId, useState, type KeyboardEvent, type ReactNode } from "react";
import { label, short, type Evidence, plain } from "@/lib/cockpit";
import { type WalletEdge, type WalletGraph } from "@/lib/solana";
import { useRead } from "./shell";
import { Details, Empty, Failed, Loading, Table, Tag } from "./ui";

// The evidenced relations around one wallet as a bounded, deterministic radial
// picture: the wallet in the centre, its direct counterparties on the first
// ring, their counterparties on the second. Nothing is drawn that the wallet
// database does not hold; an unread or timed-out query is an error, never an
// empty graph ("no relation" would be a claim the result cannot support).

export type Depth = 1 | 2;
export type Direction = "in" | "out" | "both";

// The API also states whether a node is a potential hub (an unlabelled large
// distributor); the shared type does not carry it yet.
type GraphNode = WalletGraph["nodes"][number] & { hub?: boolean | null };

const RELATIONS: Record<string, string> = {
  FUNDING_PROVEN: "Erstfinanzierung (FUNDING_PROVEN)",
  SOL_TRANSFER: "SOL-Transfer",
  TOKEN_TRANSFER: "Token-Transfer",
  FEE_PAYER: "Gebührenzahler",
  CREATOR: "Ersteller",
  COMMON_CONTROL_SUSPECTED: "Gemeinsame Kontrolle vermutet",
  UNKNOWN: "Unbekannte Beziehung",
};

export function relationLabel(code: string): string {
  return RELATIONS[code] ?? plain(code, 40);
}

// A query that could not be read at all: its result says nothing.
const UNREAD: Record<string, string> = {
  TIMEOUT: "Zeitüberschreitung der Abfrage (TIMEOUT)",
  CONNECTION_TIMEOUT:
    "Wallet-Datenbank nicht rechtzeitig erreichbar (CONNECTION_TIMEOUT)",
  BUSY: "Zu viele Graph-Abfragen gleichzeitig (BUSY)",
};

export function truncationLabel(reason: string): string {
  const [code, address] = reason.split(":", 2);
  const who = address ? ` bei ${short(plain(address, 44))}` : "";
  if (code === "MAX_NODES") return "Höchstzahl an Knoten erreicht";
  if (code === "MAX_EDGES") return "Höchstzahl an Kanten erreicht";
  if (code === "PER_NODE_EDGE_LIMIT")
    return `Kantenlimit je Knoten erreicht${who}`;
  if (code === "POTENTIAL_HUB")
    return `Mögliche Verteiler-Wallet${who}, nicht weiter verfolgt`;
  return UNREAD[code] ?? plain(reason, 80);
}

// Evidence of one value edge: a transaction signature on a final block proves
// it; a synthetic fixture edge proves nothing about the chain.
export function edgeProof(edge: {
  signature: string | null;
  finality: string;
  is_fixture: boolean;
}): { evidence: Evidence; text: string } {
  if (edge.is_fixture)
    return { evidence: "excluded", text: "Fixture (synthetisch)" };
  if (!edge.signature)
    return { evidence: "missing", text: "Unbekannt: ohne Signatur" };
  if (edge.finality === "FINALIZED" || edge.finality === "CONFIRMED")
    return { evidence: "measured", text: "Belegt" };
  return { evidence: "pending", text: "Finalität offen" };
}

function edgeStyle(edge: WalletEdge) {
  const value = ["FUNDING_PROVEN", "SOL_TRANSFER", "TOKEN_TRANSFER"].includes(
    edge.relation,
  );
  const dash = value
    ? undefined
    : edge.relation === "FEE_PAYER"
      ? "8 5"
      : "2 5";
  const colour = edge.is_fixture
    ? "var(--ck-derived)"
    : edge.relation === "FUNDING_PROVEN"
      ? "var(--ck-measured)"
      : value
        ? "var(--ck-context)"
        : "var(--ck-muted)";
  const marker = edge.is_fixture
    ? "fixture"
    : edge.relation === "FUNDING_PROVEN"
      ? "proven"
      : value
        ? "value"
        : "other";
  return {
    dash,
    colour,
    marker,
    width: edge.relation === "FUNDING_PROVEN" ? 3 : 2,
  };
}

const WIDTH = 720;
const HEIGHT = 500;
const CX = WIDTH / 2;
const CY = HEIGHT / 2;
const RINGS: Record<number, { rx: number; ry: number }> = {
  1: { rx: 160, ry: 120 },
  2: { rx: 300, ry: 210 },
};
const RADIUS = { root: 14, node: 10 };

interface Placed {
  node: GraphNode;
  x: number;
  y: number;
  angle: number;
}

// Deterministic: the same graph always gives the same picture. Ring one is
// ordered by address; a ring-two node sits near its first ring-one neighbour.
export function radialLayout(graph: WalletGraph): Map<string, Placed> {
  const placed = new Map<string, Placed>();
  const nodes = graph.nodes as GraphNode[];
  const root = nodes.find((node) => node.address === graph.root);
  if (root) placed.set(root.address, { node: root, x: CX, y: CY, angle: 0 });
  const ring = (depth: number) =>
    nodes.filter(
      (node) =>
        node.address !== graph.root && Math.min(node.depth, 2) === depth,
    );
  const put = (items: GraphNode[], depth: number, offset: number) => {
    const { rx, ry } = RINGS[depth];
    items.forEach((node, index) => {
      const angle =
        -Math.PI / 2 +
        offset +
        (2 * Math.PI * index) / Math.max(items.length, 1);
      placed.set(node.address, {
        node,
        angle,
        x: CX + rx * Math.cos(angle),
        y: CY + ry * Math.sin(angle),
      });
    });
  };
  const first = ring(1).sort((a, b) => a.address.localeCompare(b.address));
  put(first, 1, 0);
  const parentAngle = (address: string) => {
    const angles = graph.edges
      .filter((edge) => edge.source === address || edge.target === address)
      .map((edge) => (edge.source === address ? edge.target : edge.source))
      .map((other) => placed.get(other))
      .filter(
        (item): item is Placed => item !== undefined && item.node.depth === 1,
      )
      .map((item) => item.angle);
    return angles.length ? Math.min(...angles) : Number.POSITIVE_INFINITY;
  };
  const second = ring(2)
    .map((node) => ({ node, parent: parentAngle(node.address) }))
    .sort(
      (a, b) =>
        a.parent - b.parent || a.node.address.localeCompare(b.node.address),
    )
    .map((item) => item.node);
  put(second, 2, second.length ? Math.PI / second.length / 2 : 0);
  return placed;
}

function Controls({
  depth,
  direction,
  onDepth,
  onDirection,
}: {
  depth: Depth;
  direction: Direction;
  onDepth: (value: Depth) => void;
  onDirection: (value: Direction) => void;
}) {
  const directions: [Direction, string, string][] = [
    ["in", "ein", "Nur eingehende Kanten"],
    ["out", "aus", "Nur ausgehende Kanten"],
    ["both", "beide", "Ein- und ausgehende Kanten"],
  ];
  return (
    <div className="ck-toolbar">
      <div role="group" aria-label="Tiefe des Graphen" className="ck-field">
        Tiefe
        {([1, 2] as Depth[]).map((value) => (
          <button
            key={value}
            type="button"
            className="ck-button"
            aria-pressed={depth === value}
            onClick={() => onDepth(value)}
          >
            Tiefe {value}
          </button>
        ))}
      </div>
      <div role="group" aria-label="Richtung der Kanten" className="ck-field">
        Richtung
        {directions.map(([value, text, title]) => (
          <button
            key={value}
            type="button"
            className="ck-button"
            aria-pressed={direction === value}
            title={title}
            onClick={() => onDirection(value)}
          >
            {text}
          </button>
        ))}
      </div>
    </div>
  );
}

function GraphLegend() {
  const line = (dash: string | undefined, colour: string, width = 2) => (
    <svg width="36" height="10" aria-hidden="true">
      <line
        x1="2"
        y1="5"
        x2="34"
        y2="5"
        style={{ stroke: colour, strokeWidth: width }}
        strokeDasharray={dash}
      />
    </svg>
  );
  return (
    <ul
      className="ck-note"
      aria-label="Legende des Funding-Graphen"
      style={{
        listStyle: "none",
        margin: 0,
        padding: 0,
        display: "flex",
        flexWrap: "wrap",
        gap: "6px 18px",
      }}
    >
      <li>
        {line(undefined, "var(--ck-measured)", 3)} Erstfinanzierung einer leeren
        Wallet (FUNDING_PROVEN)
      </li>
      <li>{line(undefined, "var(--ck-context)")} SOL- oder Token-Transfer</li>
      <li>{line("8 5", "var(--ck-muted)")} Gebührenzahler (FEE_PAYER)</li>
      <li>{line("2 5", "var(--ck-muted)")} Sonstige Beziehung</li>
      <li>
        {line(undefined, "var(--ck-derived)")} „F“: synthetische Fixture-Kante
      </li>
      <li>Gestrichelter Kreis: Dienst-Wallet (Börse, Bridge, Programm)</li>
      <li>Pfeil: Richtung des Werts (von → nach)</li>
    </ul>
  );
}

function GraphPicture({
  graph,
  onSelect,
}: {
  graph: WalletGraph;
  onSelect: (address: string) => void;
}) {
  const uid = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const placed = radialLayout(graph);
  const degree = new Map<string, number>();
  for (const edge of graph.edges) {
    degree.set(edge.source, (degree.get(edge.source) ?? 0) + 1);
    degree.set(edge.target, (degree.get(edge.target) ?? 0) + 1);
  }
  const markers: [string, string][] = [
    ["proven", "var(--ck-measured)"],
    ["value", "var(--ck-context)"],
    ["other", "var(--ck-muted)"],
    ["fixture", "var(--ck-derived)"],
  ];
  const keyed = (address: string) => (event: KeyboardEvent<SVGGElement>) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      onSelect(address);
    }
  };
  const titleId = `${uid}-title`;
  return (
    <svg
      className="ck-graph"
      viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
      role="group"
      aria-labelledby={titleId}
    >
      <title id={titleId}>
        {`Funding-Graph um ${short(graph.root)}: ${graph.nodes.length} Knoten, ${graph.edges.length} Kanten. Jeder Knoten ist per Tab erreichbar; Enter oder Leertaste öffnet ihn im Detail.`}
      </title>
      <defs>
        {markers.map(([name, colour]) => (
          <marker
            key={name}
            id={`${uid}-${name}`}
            viewBox="0 0 10 10"
            refX="9"
            refY="5"
            markerWidth="7"
            markerHeight="7"
            orient="auto-start-reverse"
          >
            <path d="M0,0 L10,5 L0,10 z" style={{ fill: colour }} />
          </marker>
        ))}
      </defs>
      <g aria-hidden="true">
        {graph.edges.map((edge) => {
          const from = placed.get(edge.source);
          const to = placed.get(edge.target);
          if (!from || !to) return null;
          const dx = to.x - from.x;
          const dy = to.y - from.y;
          const length = Math.hypot(dx, dy) || 1;
          const end =
            (to.node.address === graph.root ? RADIUS.root : RADIUS.node) + 3;
          const start =
            from.node.address === graph.root ? RADIUS.root : RADIUS.node;
          const style = edgeStyle(edge);
          return (
            <g key={edge.id} data-relation={edge.relation}>
              <line
                x1={from.x + (dx / length) * start}
                y1={from.y + (dy / length) * start}
                x2={to.x - (dx / length) * end}
                y2={to.y - (dy / length) * end}
                style={{ stroke: style.colour, strokeWidth: style.width }}
                strokeDasharray={style.dash}
                markerEnd={`url(#${uid}-${style.marker})`}
              />
              {edge.is_fixture ? (
                <text
                  x={(from.x + to.x) / 2}
                  y={(from.y + to.y) / 2 - 4}
                  textAnchor="middle"
                  style={{ fill: "var(--ck-derived)", fontWeight: 700 }}
                >
                  F
                </text>
              ) : null}
            </g>
          );
        })}
      </g>
      {[...placed.values()].map(({ node, x, y }) => {
        const root = node.address === graph.root;
        const radius = root ? RADIUS.root : RADIUS.node;
        const right = x >= CX;
        const parts = [
          root
            ? `Ausgangs-Wallet ${short(node.address)}`
            : `Wallet ${short(node.address)}, ${node.depth === 1 ? "direkte Gegenpartei" : "zweiter Schritt"}`,
          `${degree.get(node.address) ?? 0} Kanten`,
        ];
        if (node.service) parts.push("Dienst-Wallet, nicht weiter verfolgt");
        if (node.hub) parts.push("mögliche Verteiler-Wallet");
        else if (!root && !node.expanded && !node.service)
          parts.push("nicht weiter verfolgt");
        parts.push(
          root
            ? "bereits im Detail geöffnet"
            : "Enter oder Leertaste öffnet sie im Detail",
        );
        return (
          <g
            key={node.address}
            className="ck-node"
            role="button"
            tabIndex={0}
            aria-label={parts.join(", ")}
            aria-current={root ? "true" : undefined}
            data-address={node.address}
            onClick={() => onSelect(node.address)}
            onKeyDown={keyed(node.address)}
          >
            <title>{plain(node.address, 44)}</title>
            <circle
              cx={x}
              cy={y}
              r={radius}
              style={{
                fill: node.service
                  ? "var(--ck-excluded-bg)"
                  : root
                    ? "var(--ck-accent)"
                    : "var(--ck-surface)",
                stroke: node.service
                  ? "var(--ck-excluded)"
                  : "var(--ck-accent)",
                strokeWidth: 2.5,
              }}
              strokeDasharray={node.service ? "4 3" : undefined}
            />
            <text
              x={root ? x : x + (right ? radius + 6 : -radius - 6)}
              y={root ? y + radius + 16 : y + 4}
              textAnchor={root ? "middle" : right ? "start" : "end"}
              style={{ fontWeight: root ? 700 : 500 }}
            >
              {short(node.address)}
              {node.service ? " · Dienst" : ""}
              {node.hub ? " · Verteiler?" : ""}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

function EdgeTable({ graph }: { graph: WalletGraph }) {
  return (
    <Table
      caption="Kanten des Funding-Graphen"
      head={[
        { text: "Von" },
        { text: "Nach" },
        { text: "Beziehung" },
        { text: "Betrag (roh)", numeric: true },
        { text: "Signatur" },
        { text: "Finalität" },
        { text: "Beleg" },
      ]}
    >
      {graph.edges.map((edge) => {
        const proof = edgeProof(edge);
        return (
          <tr key={edge.id}>
            <td className="ck-mono">{short(edge.source)}</td>
            <td className="ck-mono">{short(edge.target)}</td>
            <td>{relationLabel(edge.relation)}</td>
            <td className="ck-num">
              {edge.amount_raw ? plain(edge.amount_raw, 40) : "–"}
              {edge.asset ? ` ${plain(edge.asset, 12)}` : ""}
            </td>
            <td className="ck-mono">
              {edge.signature ? short(edge.signature) : "keine"}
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

// The interactive funding graph of one wallet: depth and direction controls,
// the picture, its legend and the same edges as a table.
export function WalletGraphView({
  address,
  onSelect,
}: {
  address: string;
  onSelect: (address: string) => void;
}) {
  const [depth, setDepth] = useState<Depth>(1);
  const [direction, setDirection] = useState<Direction>("both");
  const query = new URLSearchParams({
    depth: String(depth),
    direction,
  });
  const polled = useRead<WalletGraph>(`wallets/${address}/graph?${query}`);
  let body: ReactNode;
  if (polled.state === "loading") body = <Loading what="Funding-Graph" />;
  else if (polled.state === "error")
    body = <Failed what="Funding-Graph" message={polled.message} />;
  else {
    const graph = polled.data;
    const unread = graph.truncation_reasons.find((reason) => reason in UNREAD);
    if (unread || !graph.nodes.some((node) => node.address === graph.root)) {
      body = (
        <Failed
          what="Funding-Graph"
          message={`${
            unread ? UNREAD[unread] : "Ergebnis ohne Ausgangs-Wallet"
          }. Aus diesem Ergebnis lässt sich nichts über Beziehungen sagen, auch nicht, dass es keine gibt`}
        />
      );
    } else if (graph.edges.length === 0) {
      body = (
        <Empty>
          <strong>Keine belegte Beziehung in der Wallet-Datenbank.</strong>
          Das ist fehlender Beleg (Transfers dieser Wallet wurden nicht oder
          nicht vollständig gelesen), kein Beleg dafür, dass es keine
          Finanzierung gibt.
        </Empty>
      );
    } else {
      const fixture = graph.edges.some((edge) => edge.is_fixture);
      body = (
        <figure style={{ margin: 0, display: "grid", gap: 12 }}>
          {fixture ? (
            <div className="ck-banner" data-tone="warn" role="note">
              <Tag evidence="excluded">Synthetische Fixture-Kanten</Tag>
              Mit „F“ markierte Kanten sind Testdaten und belegen nichts auf der
              Chain.
            </div>
          ) : null}
          <GraphPicture graph={graph} onSelect={onSelect} />
          <figcaption className="ck-note">
            {graph.nodes.length} Knoten, {graph.edges.length} Kanten, Tiefe{" "}
            {graph.depth}. {graph.note ? plain(graph.note, 200) : null}
          </figcaption>
          <GraphLegend />
          <Details summary="Kanten als Tabelle">
            <EdgeTable graph={graph} />
          </Details>
        </figure>
      );
    }
    if (graph.truncated && !unread && graph.truncation_reasons.length > 0) {
      body = (
        <>
          <div className="ck-banner" data-tone="warn" role="note">
            <strong>Graph gekürzt.</strong>
            <ul aria-label="Gründe der Kürzung" style={{ margin: 0 }}>
              {graph.truncation_reasons.map((reason) => (
                <li key={reason}>{truncationLabel(reason)}</li>
              ))}
            </ul>
          </div>
          {body}
        </>
      );
    }
  }
  return (
    <section aria-label="Funding-Graph" style={{ display: "grid", gap: 12 }}>
      <h3>Funding-Graph</h3>
      <Controls
        depth={depth}
        direction={direction}
        onDepth={setDepth}
        onDirection={setDirection}
      />
      {body}
    </section>
  );
}
