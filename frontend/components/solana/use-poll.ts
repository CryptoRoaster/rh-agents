"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { readSolana } from "@/lib/solana";

export type Polled<T> =
  | { state: "loading" }
  | { state: "error"; message: string; stale: T | null }
  | { state: "ready"; data: T; fetchedAt: number };

// A read-only GET, repeated while `intervalMs` is set. A failed read becomes an
// explicit error (the last data is kept only as visibly stale), never zero.
export function usePoll<T>(
  path: string | null,
  intervalMs: number | null,
  version: number,
) {
  const [polled, setPolled] = useState<Polled<T>>({ state: "loading" });
  const last = useRef<T | null>(null);
  const load = useCallback(async () => {
    if (path === null) return;
    try {
      const data = await readSolana<T>(path);
      last.current = data;
      setPolled({ state: "ready", data, fetchedAt: Date.now() });
    } catch (error) {
      setPolled({
        state: "error",
        message: error instanceof Error ? error.message : "unavailable",
        stale: last.current,
      });
    }
  }, [path]);
  useEffect(() => {
    last.current = null;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setPolled({ state: "loading" });
    void load();
  }, [load, version]);
  useEffect(() => {
    if (intervalMs === null || path === null) return;
    const id = setInterval(() => void load(), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs, load, path]);
  return polled;
}
