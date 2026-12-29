import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "RH Agents · Übersicht",
  description:
    "Multi-Agent-On-Chain-Trading-Konsole. Echte Marktbeobachtungen und klar gekennzeichnete Paper-Vorschauen.",
};

export default function RootLayout({
  children,
}: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="de" data-scroll-behavior="smooth">
      <body>{children}</body>
    </html>
  );
}
