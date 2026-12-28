"use client";
import Link from "next/link";
import { duration, num } from "@/lib/cockpit";
import type { DataQuality } from "@/lib/data-quality";
import { share } from "@/lib/strategy";
import { useRead } from "./shell";
import { Empty, Figure, Figures, Panel, Read } from "./ui";

// How much of what was captured can be judged: the short form of the research
// page's data quality, beside the wallets it limits.
export function CapturePanel() {
  const found = useRead<DataQuality>("strategy-research/quality?period=7d");
  return (
    <Panel title="Marktdaten zu den Wallets, 7 Tage" id="capture-quality">
      <Read polled={found} what="Marktdaten">
        {(data) => {
          if (!data.available)
            return (
              <Empty>
                <strong>Noch nicht verfügbar.</strong> Die Wallet-Datenbank
                kennt die nötigen Tabellen noch nicht oder ist nicht verbunden.
              </Empty>
            );
          const { durations: d, security, capture } = data.current;
          const long = d.markets_reaching["300"] ?? 0;
          const pools = Object.values(data.pools).reduce((a, b) => a + b, 0);
          const uptime =
            capture.connected_seconds + capture.outage_seconds > 0
              ? capture.connected_seconds /
                (capture.connected_seconds + capture.outage_seconds)
              : null;
          return (
            <>
              <Figures>
                <Figure
                  value={`${num(security.markets)} / ${num(d.markets_with_trades)}`}
                  label="Märkte mit Sicherheitsnachweis"
                  hint={
                    data.activation.security.enabled
                      ? `${num(security.markets_live)} im laufenden Betrieb gemessen`
                      : "Messung im Betrieb nicht freigegeben; Nachweise aus Pilotläufen"
                  }
                  evidence={security.markets ? "measured" : "missing"}
                />
                <Figure
                  value={`${num(long)} / ${num(d.markets)}`}
                  label="Märkte über 5 Minuten lückenlos beobachtet"
                  hint={`Abonnement im Median ${duration(d.subscription_median)}`}
                  evidence="measured"
                />
                <Figure
                  value={
                    pools
                      ? `${num(data.pools.POOL_STATE_VERIFIED ?? 0)} / ${num(pools)}`
                      : "keine Messung"
                  }
                  label="PumpSwap-Pools mit belegtem Zustand"
                  hint={
                    data.activation.observation.enabled
                      ? "Erfassung aktiv"
                      : "Erfassung nicht freigegeben"
                  }
                  evidence={pools ? "measured" : "missing"}
                />
                <Figure
                  value={share(uptime)}
                  label="Verbindung während der Erfassung"
                  hint={`${duration(capture.outage_seconds)} unterbrochen, ${num(capture.reconnects)} neue Verbindungen; geplante Budgetpausen zählen nicht`}
                  evidence="measured"
                />
              </Figures>
              <p className="ck-note">
                <Link href="/solana/strategy-research?panel=quality&period=7d">
                  Datenqualität im Detail →
                </Link>{" "}
                ·{" "}
                <Link href="/solana/strategy-research?panel=costs">
                  Kosten und Budget →
                </Link>
              </p>
            </>
          );
        }}
      </Read>
    </Panel>
  );
}
