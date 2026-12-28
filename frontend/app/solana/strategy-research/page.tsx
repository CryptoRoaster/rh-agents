import type { Metadata } from "next";
import { StrategyResearch } from "@/components/solana/ck/strategy/area";

export const metadata: Metadata = {
  title: "Solana Intelligence · Strategy Research",
  description:
    "Drei Ansätze im Vergleich: rechnerische Auswertung aufgezeichneter Märkte, keine Handelsfreigabe.",
};

export default function Page() {
  return <StrategyResearch />;
}
