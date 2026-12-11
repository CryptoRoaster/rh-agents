import type { Metadata } from "next";
import { WalletArea } from "@/components/solana/ck/areas/wallets";

export const metadata: Metadata = {
  title: "Solana Intelligence · Wallet Intelligence",
  description:
    "Wallets, Rollen und belegte Funding-Beziehungen mit ihrer Abdeckung.",
};

export default function Page() {
  return <WalletArea />;
}
