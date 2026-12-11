import type { Metadata } from "next";
import { AgentStatusPage } from "@/components/console/agent-status";

export const metadata: Metadata = {
  title: "RH Agents · Agenten",
  description:
    "Entwicklungsstand der zehn Agentenrollen aus Code und Dokumentation. Keine Laufzeit-Telemetrie.",
};

export default function AgentsPage() {
  return <AgentStatusPage />;
}
