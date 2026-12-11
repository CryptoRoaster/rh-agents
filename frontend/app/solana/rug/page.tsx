import type { Metadata } from "next";
import { RugArea } from "@/components/solana/ck/areas/rug";

export const metadata: Metadata = {
  title: "Solana Intelligence · Rug Intelligence",
  description:
    "Erklärbare Auffälligkeiten mit Herkunft und Aussagegrenze, keine Betrugsurteile.",
};

export default function Page() {
  return <RugArea />;
}
