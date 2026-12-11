"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { readSolana } from "@/lib/solana";

export type Polled<T> =
  | { state: "loading" }
  | { state: "error"; message: string; stale: T | null }
  | { state: "ready"; data: T; fetchedAt: number };

// A read-only GET, repeated while `intervalMs` is set. A failed read becomes an
// explicit error (the last data is kept only as visibly stale), never zero.
// An answer for a path that is no longer requested is dropped, so a slow
// response can never show data for a filter the user already left.
export function usePoll<T>(
  path: string | null,
  intervalMs: number | null,
  version: number,
) {
  const [polled, setPolled] = useState<Polled<T>>({ state: "loading" });
  const last = useRef<T | null>(null);
  const active = useRef<string | null>(path);
  const load = useCallback(async () => {
    if (path === null) return;
    try {
      const data = await readSolana<T>(path);
      if (active.current !== path) return;
      last.current = data;
      setPolled({ state: "ready", data, fetchedAt: Date.now() });
    } catch (error) {
      if (active.current !== path) return;
      setPolled({
        state: "error",
        message: error instanceof Error ? error.message : "unavailable",
        stale: last.current,
      });
    }
  }, [path]);
  useEffect(() => {
    active.current = path;
    last.current = null;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setPolled({ state: "loading" });
    void load();
  }, [load, path, version]);
  useEffect(() => {
    if (intervalMs === null || path === null) return;
    const id = setInterval(() => void load(), intervalMs);
    return () => clearInterval(id);
  }, [intervalMs, load, path]);
  return polled;
}
