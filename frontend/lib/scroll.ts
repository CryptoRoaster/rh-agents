"use client";
import { useEffect } from "react";

// Going back to a list lands where it was left. The browser does that only when the
// content is already there; these pages load theirs afterwards, so the position is
// kept here and applied once the page is tall enough again.

const places = new Map<string, number>();
// Where a return under way has to land. It is read at the very start: the page being
// left still reports scroll positions while the address is already the other one.
let target = 0;
// When the page last changed. The router may show it before the browser reports the
// step back, or after; whichever comes second starts the return.
let arrived = -Infinity;
let stop = () => undefined as void;

function start() {
  const top = target;
  target = 0;
  stop();
  if (!top) return;
  let left = 50;
  // Whoever starts to scroll or type decides where the page stands.
  const own = ["wheel", "touchstart", "keydown"] as const;
  const id = setInterval(() => {
    const room = document.documentElement.scrollHeight - window.innerHeight;
    if (room < top && --left > 0) return;
    stop();
    window.scrollTo({
      top: Math.min(top, Math.max(room, 0)),
      behavior: "instant",
    });
  }, 100);
  stop = () => {
    clearInterval(id);
    for (const name of own) window.removeEventListener(name, stop);
    stop = () => undefined;
  };
  for (const name of own)
    window.addEventListener(name, stop, { passive: true });
}

export function useScrollMemory(pathname: string) {
  useEffect(() => {
    const here = () => window.location.pathname + window.location.search;
    const keep = () => places.set(here(), window.scrollY);
    const back = () => {
      target = places.get(here()) ?? 0;
      if (performance.now() - arrived < 500) start();
      // A step back within one page changes no page: nothing is left to restore.
      else setTimeout(() => (target = 0), 2_000);
    };
    // A link that names the way back carries data-return.
    const click = (event: MouseEvent) => {
      const from = event.target as Element | null;
      const link = from?.closest?.<HTMLAnchorElement>("a[data-return]");
      target = link ? (places.get(link.pathname + link.search) ?? 0) : 0;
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
    arrived = performance.now();
    start();
    return () => stop();
  }, [pathname]);
}
