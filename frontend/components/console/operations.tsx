"use client";
import { createContext, useContext, type ReactNode } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { usePoll, type Polled } from "@/components/solana/use-poll";
import {
  PILOT_PARAM,
  chosenPilot,
  phaseText,
  pilotPath,
  type PaperCatalog,
  type PilotView,
} from "@/lib/paper-trading";

// The main dashboard's one data source (RH-OPERATIONAL-DASHBOARD-01): the
// paper-trading API's catalog and the chosen pilot's view (its books, interim
// state, roles, activity). A running pilot is re-read every 5 s; a finished
// one does not change and is read once. Nothing is computed here.
export interface Operations {
  catalog: Polled<PaperCatalog>;
  pilot: Polled<PilotView>;
  id: string | null;
  running: boolean;
  choose: (id: string) => void;
}

const Context = createContext<Operations | null>(null);

export function OperationsProvider({ children }: { children: ReactNode }) {
  const params = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const catalog = usePoll<PaperCatalog>("paper-trading", 30_000, 0);
  const ready = catalog.state === "ready" ? catalog.data : null;
  const id = chosenPilot(params.get(PILOT_PARAM), ready);
  const running = ready?.running.includes(id ?? "") ?? false;
  const pilot = usePoll<PilotView>(pilotPath(id), running ? 5_000 : null, 0);
  const choose = (next: string) => {
    const query = new URLSearchParams(params.toString());
    query.set(PILOT_PARAM, next);
    router.replace(`${pathname}?${query}`);
  };
  return (
    <Context.Provider value={{ catalog, pilot, id, running, choose }}>
      {children}
    </Context.Provider>
  );
}

// Null outside the dashboard (a component then shows its own empty state).
export function useOperations(): Operations | null {
  return useContext(Context);
}

// The chosen pilot's view, or null while it loads or cannot be read.
export function usePilotView(): PilotView | null {
  const ops = useOperations();
  if (!ops) return null;
  if (ops.pilot.state === "ready") return ops.pilot.data;
  return null;
}

export function PilotPicker() {
  const ops = useOperations();
  const ready = ops?.catalog.state === "ready" ? ops.catalog.data : null;
  if (!ops || !ready || !ready.pilots.length) return null;
  return (
    <label className="pilot-picker">
      <span>Pilot</span>
      <select
        aria-label="Pilot für das Dashboard wählen"
        value={ops.id ?? ""}
        onChange={(event) => ops.choose(event.target.value)}
      >
        {ready.pilots.map((item) => (
          <option key={item.id} value={item.id}>
            PILOT{String(item.number).padStart(2, "0")} ·{" "}
            {phaseText(item.phase)}
          </option>
        ))}
      </select>
    </label>
  );
}

// Why the dashboard shows no pilot figures (loading, error, empty).
export function operationsProblem(ops: Operations | null): string | null {
  if (!ops) return "Keine Pilotdaten angebunden.";
  if (ops.catalog.state === "loading") return "Lade Pilotdaten …";
  if (ops.catalog.state === "error")
    return `Paper-Trading-Daten nicht erreichbar (${ops.catalog.message}). Es werden keine Ersatzwerte gezeigt.`;
  if (!ops.catalog.data.pilots.length)
    return "Noch kein Paper-Pilot vorhanden.";
  if (ops.pilot.state === "loading") return "Lade Pilot …";
  if (ops.pilot.state === "error")
    return `Pilot nicht lesbar (${ops.pilot.message}). Es werden keine Ersatzwerte gezeigt.`;
  return null;
}
