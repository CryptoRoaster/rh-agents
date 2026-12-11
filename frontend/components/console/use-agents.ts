"use client";
import { useEffect, useState } from "react";
import {
  readAgents,
  type AgentsResponse,
  type RunDetail,
} from "@/lib/agents-api";

export type AgentsState =
  | { state: "loading" }
  | { state: "error"; message: string }
  | { state: "ready"; registry: AgentsResponse; run: RunDetail | null };

// Reads the backend registry once, then the reference offline run it names.
// A failed read is shown as such; nothing falls back to a local copy.
export function useAgents(): AgentsState {
  const [loaded, setLoaded] = useState<AgentsState>({ state: "loading" });
  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const registry = await readAgents<AgentsResponse>("");
        const reference = registry.offline_evidence.reference_run;
        const run = reference
          ? await readAgents<RunDetail>(`offline/runs/${reference}`)
          : null;
        if (active) setLoaded({ state: "ready", registry, run });
      } catch (error) {
        if (active)
          setLoaded({
            state: "error",
            message: error instanceof Error ? error.message : "unavailable",
          });
      }
    })();
    return () => {
      active = false;
    };
  }, []);
  return loaded;
}
