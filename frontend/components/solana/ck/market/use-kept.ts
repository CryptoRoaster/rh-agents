"use client";
import { useState } from "react";
import type { Polled } from "../../use-poll";
import { usePoll } from "../../use-poll";
import { useCockpit } from "../shell";

// A repeated read that also remembers its last answer across a changed path.
export function useKept<T>(
  path: string | null,
  every: number | null,
): { polled: Polled<T>; kept: T | null } {
  const { version } = useCockpit();
  const polled = usePoll<T>(path, every, version);
  const [kept, setKept] = useState<T | null>(null);
  if (polled.state === "ready" && polled.data !== kept) setKept(polled.data);
  return { polled, kept };
}
