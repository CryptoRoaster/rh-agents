import type { Metadata } from "next";
import { IntelligenceHub } from "@/components/solana/ck/hub/area";

export const metadata: Metadata = {
  title: "Solana Intelligence · Leitstelle",
  description:
    "Gemeinsamer Stand aller Intelligence-Module: Märkte, Wallets, Strategien, Signale und Betrieb. Keine Handelsfreigabe.",
};

export default function Page() {
  return <IntelligenceHub />;
}
