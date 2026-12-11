import type { Metadata } from "next";
import { OverviewArea } from "@/components/solana/ck/areas/overview";

export const metadata: Metadata = {
  title: "Solana Intelligence · Übersicht",
  description:
    "Lesendes Solana-Cockpit: Beobachtungen und Auswertungen, keine Handelsempfehlungen.",
};

export default function SolanaPage() {
  return <OverviewArea />;
}
