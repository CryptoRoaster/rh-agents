import { Suspense } from "react";
import { Dashboard } from "@/components/dashboard";

export default function Home() {
  // The dashboard reads its `?pilot=` on the client; Suspense keeps the rest static.
  return (
    <Suspense>
      <Dashboard />
    </Suspense>
  );
}
