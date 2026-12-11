import type { Metadata } from "next";
import { SystemArea } from "@/components/solana/ck/areas/system";

export const metadata: Metadata = {
  title: "Solana Intelligence · System & Budget",
  description:
    "Approval-Grenzen, technische Schutzgrenzen, Verbrauch und Reservierungen.",
};

export default function Page() {
  return <SystemArea />;
}
