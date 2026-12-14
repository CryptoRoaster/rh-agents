"use client";
import { useEffect, useState } from "react";
import {
  RUN_ID,
  readAgents,
  type AgentsResponse,
  type ModelValidation,
  type PilotReport,
  type RunDetail,
} from "@/lib/agents-api";

// The query parameter that names the offline run the page shows.
export const AGENT_RUN_PARAM = "run";

export type AgentsState =
  | { state: "loading" }
  | { state: "error"; message: string }
  | {
      state: "ready";
      registry: AgentsResponse;
      run: RunDetail | null;
      // The local model's offline validation; null when it cannot be read
      // (shown as unreachable, never replaced by other figures).
      model: ModelValidation | null;
      // The continuous pilot; null when it cannot be read.
      pilot: PilotReport | null;
    };

// Reads the backend registry once, then the reference offline run it names.
// A run the caller names (the agents page passes its `?run=`) is asked for
// explicitly; otherwise the backend's rule picks it. A failed read is shown as such; nothing falls back
// to a local copy.
export function useAgents(requested: string | null = null): AgentsState {
  const wanted = requested && RUN_ID.test(requested) ? requested : null;
  // What was loaded, and for which requested run: a result for another
  // request is never shown as the answer to this one.
  const [loaded, setLoaded] = useState<{
    key: string | null;
    value: AgentsState;
  } | null>(null);
  useEffect(() => {
    let active = true;
    (async () => {
      let value: AgentsState;
      try {
        const registry = await readAgents<AgentsResponse>(
          wanted ? `?${AGENT_RUN_PARAM}=${wanted}` : "",
        );
        const reference = registry.offline_evidence.reference_run;
        const run = reference
          ? await readAgents<RunDetail>(`offline/runs/${reference}`)
          : null;
        const model = await readAgents<ModelValidation>(
          "model-validation",
        ).catch(() => null);
        const pilot = await readAgents<PilotReport>("pilot").catch(() => null);
        value = { state: "ready", registry, run, model, pilot };
      } catch (error) {
        value = {
          state: "error",
          message: error instanceof Error ? error.message : "unavailable",
        };
      }
      if (active) setLoaded({ key: wanted, value });
    })();
    return () => {
      active = false;
    };
  }, [wanted]);
  return loaded && loaded.key === wanted ? loaded.value : { state: "loading" };
}
