import type { Metadata } from "next";
import { OperationsArea } from "@/components/solana/ck/hub/operations";

export const metadata: Metadata = {
  title: "Solana Intelligence · Betrieb & Budget",
  description:
    "Dienste, Credits, Datenqualität, Verzögerungen, Prüftermine und Datensicherung. Nur lesend.",
};

export default function Page() {
  return <OperationsArea />;
}
