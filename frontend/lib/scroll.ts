"use client";
import { useEffect } from "react";

// Going back to a list lands where it was left. The browser does that only when the
// content is already there; these pages load theirs afterwards, so the position is
// kept here and applied once the page is tall enough again.

const places = new Map<string, number>();
let returning = false;
const here = () => window.location.pathname + window.location.search;

export function useScrollMemory(pathname: string) {
  useEffect(() => {
    const keep = () => places.set(here(), window.scrollY);
    const back = () => {
      returning = true;
    };
    // A link that names the way back carries data-return.
    const click = (event: MouseEvent) => {
      const target = event.target as Element | null;
      returning = !!target?.closest?.("a[data-return]");
    };
    window.addEventListener("scroll", keep, { passive: true });
    window.addEventListener("popstate", back);
    document.addEventListener("click", click, true);
    return () => {
      window.removeEventListener("scroll", keep);
      window.removeEventListener("popstate", back);
      document.removeEventListener("click", click, true);
    };
  }, []);
  useEffect(() => {
    const top = returning ? (places.get(here()) ?? 0) : 0;
    returning = false;
    if (!top) return;
    let left = 50;
    const stop = () => clearInterval(id);
    const id = setInterval(() => {
      const room = document.documentElement.scrollHeight - window.innerHeight;
      if (room >= top || --left <= 0) {
        stop();
        window.scrollTo({ top: Math.min(top, Math.max(room, 0)) });
      }
    }, 100);
    // Whoever starts to scroll or type decides where the page stands.
    const own = ["wheel", "touchstart", "keydown"] as const;
    for (const name of own)
      window.addEventListener(name, stop, { passive: true, once: true });
    return () => {
      stop();
      for (const name of own) window.removeEventListener(name, stop);
    };
  }, [pathname]);
}
