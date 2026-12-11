import type { Metadata } from "next";
import { MonitoringArea } from "@/components/solana/ck/areas/monitoring";

export const metadata: Metadata = {
  title: "Solana Intelligence · Monitoring",
  description:
    "Beobachtungsläufe, Messfenster, Lücken, Diagnostik und Offline-Simulation.",
};

export default function Page() {
  return <MonitoringArea />;
}
