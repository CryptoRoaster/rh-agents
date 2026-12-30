import "./cockpit.css";
import "./strategy.css";
import "./signals.css";
import "./market.css";
import "./hub.css";
import { Suspense, type ReactNode } from "react";
import { CockpitShell } from "@/components/solana/ck/shell";

// The Solana Intelligence cockpit: six read-only areas and the
// views of single runs share one navigation; the latter one run selection (`lauf`).
export default function SolanaLayout({ children }: { children: ReactNode }) {
  return (
    <Suspense fallback={null}>
      <CockpitShell>{children}</CockpitShell>
    </Suspense>
  );
}
