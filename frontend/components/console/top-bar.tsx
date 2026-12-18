"use client";
import { useEffect, useState } from "react";
import { Bell, Clock3, ChevronDown } from "lucide-react";
import { PolicyMenu } from "./policy-menu";
import { StatusBadge } from "./ui";
import { usePilotView } from "./operations";
import { phaseText } from "@/lib/paper-trading";
export function TopBar() {
  const [session, setSession] = useState({
    time: "—",
    date: "Lokale Sitzung",
    elapsed: "00 h 00 min",
  });
  const [notice, setNotice] = useState(false);
  const view = usePilotView();
  const running = view?.status.phase === "RUNNING";
  const ended = running && view?.live?.phase === "ENDED";
  const fresh =
    running && view?.live && !view.live.problem && !view.live.stale && !ended;
  useEffect(() => {
    const start = Date.now();
    const tick = () => {
      const now = new Date();
      const minutes = Math.floor((now.getTime() - start) / 60000);
      setSession({
        time: now.toLocaleTimeString("de-DE"),
        date: now.toLocaleDateString("de-DE", {
          day: "2-digit",
          month: "short",
          year: "numeric",
        }),
        elapsed: `${String(Math.floor(minutes / 60)).padStart(2, "0")} h ${String(minutes % 60).padStart(2, "0")} min`,
      });
    };
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, []);
  return (
    <header className="topbar">
      <div className="product-title">
        <h1>
          rh<span>/</span>agents
        </h1>
        <p>Multi-Agent-On-Chain-Trading-Konsole</p>
      </div>
      <div className="topbar-ops">
        <div className="operation">
          <StatusBadge tone={fresh ? "green" : running ? "orange" : "slate"}>
            {view
              ? `● ${running ? (fresh ? "PILOT LÄUFT" : ended ? "STREAM BEENDET · AUSWERTUNG FOLGT" : "PILOT · STAND VERALTET") : "KEIN LAUF AKTIV"}`
              : "● PILOTSTATUS UNBEKANNT"}
          </StatusBadge>
          <small>
            {view
              ? `PILOT${String(view.number).padStart(2, "0")} · ${phaseText(view.status.phase)}`
              : "Paper-Trading-Daten nicht gelesen"}
          </small>
        </div>
        <div className="operation runtime">
          <Clock3 size={19} />
          <div>
            <small>Sitzungsdauer</small>
            <strong>{session.elapsed}</strong>
          </div>
        </div>
        <div className="operation">
          <small>Modus · Solana</small>
          <StatusBadge tone="blue">PAPER · KEINE ECHTGELD-TRADES</StatusBadge>
        </div>
        <div className="operation local-time">
          <small>{session.date} · lokal</small>
          <strong>{session.time}</strong>
        </div>
        <PolicyMenu />
        <div className="notification-wrap">
          <button
            className="icon-button"
            aria-label="Benachrichtigungen"
            aria-expanded={notice}
            onClick={() => setNotice(!notice)}
          >
            <Bell size={20} />
          </button>
          {notice && (
            <div className="notification-popover">
              <strong>Kein Benachrichtigungsdienst verbunden</strong>
              <p>
                Die Aktivität unten stammt aus den Laufdaten des gewählten
                Paper-Piloten.
              </p>
            </div>
          )}
        </div>
        <span className="avatar" aria-label="Platzhalter lokaler Nutzer">
          RH
        </span>
        <ChevronDown size={13} />
      </div>
    </header>
  );
}
