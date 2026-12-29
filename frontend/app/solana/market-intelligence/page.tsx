import type { Metadata } from "next";
import { MarketIntelligence } from "@/components/solana/ck/market/area";

export const metadata: Metadata = {
  title: "Solana Intelligence · Market Intelligence",
  description:
    "Liquidität, Handelsaktivität und Wallets im Vergleich: aufgezeichnete Märkte, keine Handelsfreigabe.",
};

export default function Page() {
  return <MarketIntelligence />;
}
