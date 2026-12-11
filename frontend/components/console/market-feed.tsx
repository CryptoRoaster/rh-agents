"use client";
import { useEffect, useState } from "react";
import { Radio, RefreshCw } from "lucide-react";
import { emptyChains, type MarketFeed } from "@/lib/market-feed";
export function MarketFeedIndicator() {
  const [feed, setFeed] = useState<MarketFeed | null>(null);
  const [loading, setLoading] = useState(true);
  const [now, setNow] = useState(0);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    let disposed = false;
    async function load() {
      setLoading(true);
      try {
        const result = await fetch("/api/market-feed", {
          signal: controller.signal,
        });
        if (!result.ok) throw new Error("unavailable");
        const data: MarketFeed = await result.json();
        if (!disposed) setFeed(data);
      } catch {
        if (!disposed) setFeed(null);
      } finally {
        if (!disposed) setLoading(false);
      }
    }
    void load();
    const poll = setInterval(load, 30000);
    const clock = setInterval(() => setNow(Date.now()), 1000);
    return () => {
      disposed = true;
      controller.abort();
      clearInterval(poll);
      clearInterval(clock);
    };
  }, [refresh]);
  return (
    <section
      className="market-feed-strip"
      aria-label="Status echter Marktdaten"
    >
      <span className="feed-source">
        <Radio size={14} />
        <strong>ECHTER MARKTFEED</strong>
        <span>GeckoTerminal</span>
      </span>
      {(feed?.chains ?? emptyChains).map((chain) => (
        <span className="chain-feed" key={chain.chain}>
          <i
            className={`dot ${chain.status === "available" ? "green" : "orange"}`}
          />
          <strong>
            {chain.chain === "robinhood" ? "Robinhood Chain" : "BSC"}
          </strong>
          <span>
            {chain.status === "available"
              ? `${chain.count}${chain.capped ? "+" : ""} sichtbare Märkte`
              : loading
                ? "Verbinde …"
                : "Nicht verfügbar"}
          </span>
          <small>
            {chain.observedAt
              ? `zuletzt vor ${Math.max(0, Math.floor(((now || Date.parse(feed!.checkedAt)) - Date.parse(chain.observedAt)) / 1000))} s`
              : "Aktualität —"}
          </small>
          <small>
            {(() => {
              const runtime = feed?.runtimeChains?.find(
                (item) => item.chain === chain.chain,
              );
              if (!runtime) return "Runtime nicht verfügbar";
              if (!runtime.configured) return "RPC / WSS: NICHT KONFIGURIERT";
              return `RPC konfiguriert · WSS ${runtime.connected ? "verbunden" : runtime.state.toLowerCase()} · Head ${runtime.headAge === null ? "—" : `vor ${runtime.headAge} s`}`;
            })()}
          </small>
        </span>
      ))}
      <button
        className="feed-refresh"
        onClick={() => setRefresh((x) => x + 1)}
        disabled={loading}
        aria-label="Aufgezeichnete Marktdaten neu laden"
      >
        <RefreshCw size={12} />
        alle 30 s
      </button>
    </section>
  );
}
