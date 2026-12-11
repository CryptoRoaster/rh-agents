import type { Metadata } from "next";
import { TokenArea } from "@/components/solana/ck/areas/tokens";

export const metadata: Metadata = {
  title: "Solana Intelligence · Token Discovery",
  description:
    "Launches, Migrationen, Launch-Modi, Preisqualität, Finality und Outcomes pro Lauf.",
};

export default function Page() {
  return <TokenArea />;
}
