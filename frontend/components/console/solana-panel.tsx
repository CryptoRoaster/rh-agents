"use client";
import Link from "next/link";
import {
  FlaskConical,
  Activity,
  ArrowUpRight,
  Coins,
  Gauge,
  LayoutDashboard,
  ShieldAlert,
  Wallet,
} from "lucide-react";
import { num, type Overview } from "@/lib/cockpit";
import { usePoll, type Polled } from "@/components/solana/use-poll";
import { PanelHeading } from "./ui";

const AREAS = [
  { href: "/solana", title: "Übersicht", icon: LayoutDashboard },
  { href: "/solana/token", title: "Token Discovery", icon: Gauge },
  { href: "/solana/wallets", title: "Wallet Intelligence", icon: Wallet },
  {
    href: "/solana/strategy-research",
    title: "Strategy Research",
    icon: FlaskConical,
  },
  { href: "/solana/rug", title: "Rug Intelligence", icon: ShieldAlert },
  { href: "/solana/monitoring", title: "Monitoring", icon: Activity },
  { href: "/solana/system", title: "System & Budget", icon: Coins },
] as const;

// Real Solana observations on the dashboard: the latest recorded run, read
// once from the read-only Solana API. Nothing here is demo data, and a failed
// read shows the error instead of a number.
export function SolanaPanel() {
  const overview = usePoll<Overview>("overview", null, 0);
  return (
    <section
      className="panel solana-panel"
      id="solana"
      data-source="recorded"
      lang="de"
    >
      <PanelHeading title="Solana Intelligence">
        <span className="real-label">ECHTE DATEN</span>
        <span className="subtle-label">
          aufgezeichnete Beobachtung · nur lesend
        </span>
      </PanelHeading>
      <div className="solana-panel-body">
        <SolanaFigures overview={overview} />
        <nav className="solana-panel-links" aria-label="Solana-Bereiche">
          {AREAS.map((area) => {
            const Icon = area.icon;
            return (
              <Link key={area.href} href={area.href}>
                <Icon size={16} aria-hidden="true" />
                {area.title}
                <ArrowUpRight size={13} aria-hidden="true" />
              </Link>
            );
          })}
        </nav>
      </div>
    </section>
  );
}

function SolanaFigures({ overview }: { overview: Polled<Overview> }) {
  if (overview.state === "loading")
    return (
      <p className="solana-panel-state" role="status">
        Lade aufgezeichnete Solana-Daten …
      </p>
    );
  if (overview.state === "error")
    return (
      <p className="solana-panel-state" data-tone="error" role="status">
        Solana-Schnittstelle nicht erreichbar ({overview.message}). Es werden
        keine Ersatzwerte gezeigt.
      </p>
    );
  const data = overview.data;
  const run = data.observation.latest_run;
  const classes = data.coverage.value_classes;
  const windows = Object.values(classes).reduce((sum, n) => sum + n, 0);
  const budget = data.budget.find((item) => item.run === data.selection.label);
  return (
    <div className="solana-panel-figures">
      <p className="solana-panel-run">
        {data.observation.running ? (
          <strong>Live-Beobachtung läuft.</strong>
        ) : (
          <strong>Kein Lauf aktiv.</strong>
        )}{" "}
        {run
          ? `Zuletzt beobachtet: ${run.label}${run.stopped_at ? `, beendet ${new Date(run.stopped_at).toLocaleString("de-DE", { dateStyle: "short", timeStyle: "short" })}` : ""}.`
          : "Noch kein Lauf aufgezeichnet."}{" "}
        Werte für {data.selection.label}.
      </p>
      <dl>
        <div>
          <dt>Launches im Lauf</dt>
          <dd>{num(data.discovery.launches)}</dd>
          <small>gemessen</small>
        </div>
        <div>
          <dt>Launches zur Prüfung</dt>
          <dd>{num(data.anomalies.launches_review)}</dd>
          <small>abgeleitet · kein Betrugsurteil</small>
        </div>
        <div>
          <dt>Messfenster gemessen</dt>
          <dd>
            {num(classes.MEASURED ?? 0)}
            <span> / {num(windows)}</span>
          </dd>
          <small>Rest ausstehend oder nicht vergleichbar</small>
        </div>
        <div>
          <dt>Credits abgerechnet</dt>
          <dd>
            {budget?.credits_billed == null
              ? "unbekannt"
              : num(budget.credits_billed)}
            {budget?.approval_credits_limit != null ? (
              <span> / {num(budget.approval_credits_limit)} genehmigt</span>
            ) : null}
          </dd>
          <small>
            {budget
              ? `${num(budget.credits_reserved)} reserviert`
              : "kein Budget für diesen Lauf"}
          </small>
        </div>
      </dl>
    </div>
  );
}
