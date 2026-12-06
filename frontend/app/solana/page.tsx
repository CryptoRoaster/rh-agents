import type { Metadata } from "next";
import { SolanaCockpit } from "@/components/solana/cockpit";

export const metadata: Metadata = {
  title: "RH Agents · Solana Discovery",
  description:
    "Read-only Solana launch observation cockpit. Observations, not trade recommendations.",
};

export default function SolanaPage() {
  return <SolanaCockpit />;
}
