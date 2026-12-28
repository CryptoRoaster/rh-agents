import "./cockpit.css";
import "./strategy.css";
import { Suspense, type ReactNode } from "react";
import { CockpitShell } from "@/components/solana/ck/shell";

// The Solana Intelligence cockpit: seven read-only areas sharing one navigation
// and one run selection (the `lauf` query parameter).
export default function SolanaLayout({ children }: { children: ReactNode }) {
  return (
    <Suspense fallback={null}>
      <CockpitShell>{children}</CockpitShell>
    </Suspense>
  );
}
