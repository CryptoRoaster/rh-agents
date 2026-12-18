import type { Metadata } from "next";
import { PaperTradingArea } from "@/components/solana/ck/areas/paper-trading";

export const metadata: Metadata = {
  title: "Solana Intelligence · Paper Trading",
  description:
    "Virtuelle Bücher der Stream-Paper-Piloten: Ergebnisse, Positionen, Bot-Status. Nur lesend.",
};

export default function Page() {
  return <PaperTradingArea />;
}
