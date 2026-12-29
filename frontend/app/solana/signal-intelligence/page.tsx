import type { Metadata } from "next";
import { SignalIntelligence } from "@/components/solana/ck/signals/area";

export const metadata: Metadata = {
  title: "Solana Intelligence · Signale",
  description:
    "Beobachtete Signale, ihre Belege und ihr hypothetisches Ergebnis. Keine Handelsfreigabe.",
};

export default function Page() {
  return <SignalIntelligence />;
}
