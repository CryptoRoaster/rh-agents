import type { Metadata } from "next";
import { Suspense } from "react";
import { AgentStatusPage } from "@/components/console/agent-status";

export const metadata: Metadata = {
  title: "RH Agents · Agenten",
  description:
    "Die zehn Agentenrollen aus der Backend-Registry mit Offline-Befunden auf aufgezeichneten Daten. Keine Laufzeit-Telemetrie.",
};

export default function AgentsPage() {
  // The page reads its `?run=` on the client; Suspense keeps the rest static.
  return (
    <Suspense>
      <AgentStatusPage />
    </Suspense>
  );
}
