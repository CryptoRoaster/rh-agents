"use client";
import { useState } from "react";
import type { Polled } from "../../use-poll";
import { usePoll } from "../../use-poll";
import { useCockpit } from "../shell";

// A repeated read that also remembers its last answer across a changed path.
// `moved`: that answer belongs to another path, i.e. to the selection before.
export function useKept<T>(
  path: string | null,
  every: number | null,
): { polled: Polled<T>; kept: T | null; moved: boolean } {
  const { version } = useCockpit();
  const polled = usePoll<T>(path, every, version);
  const [last, setLast] = useState<{ path: string | null; data: T } | null>(
    null,
  );
  if (polled.state === "ready" && polled.data !== last?.data)
    setLast({ path, data: polled.data });
  return {
    polled,
    kept: last?.data ?? null,
    moved: last !== null && last.path !== path,
  };
}
