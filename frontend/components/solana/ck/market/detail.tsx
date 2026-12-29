"use client";
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { Check as Tick, Copy, X } from "lucide-react";
import { signalsHref } from "@/lib/signals";
import {
  age,
  amount,
  count,
  isAddress,
  moment,
  price,
  share,
  shortMint,
  signedShare,
  sols,
  title,
  tone,
  venueText,
  word,
  type Basis,
  type Group,
  type MarketDetail,
  type MarketWallets,
  type RiskItem,
  type ScorePart,
} from "@/lib/market";
import { Metric, Segments, Stat, Track } from "../strategy/parts";
import type { MarketNavigation } from "./area";
import { Activity, Charts } from "./charts";
import {
  AtLeast,
  CheckPill,
  Liquidity,
  Live,
  None,
  People,
  Score,
  StarButton,
  TokenBadge,
  TokenName,
  Volume1h,
} from "./parts";
import { useKept } from "./use-kept";

// One token beside the comparison. A modal dialog: Escape, the backdrop and the button
// close it; the page behind keeps its scroll position and its filters.

type Ready = Extract<MarketDetail, { available: true }>;
export const TABS = [
  ["markt", "Markt"],
  ["wallets", "Wallets"],
  ["sicherheit", "Sicherheit"],
  ["prioritaet", "Priorität"],
] as const;
export type Tab = (typeof TABS)[number][0];

export function Drawer({
  label,
  head,
  wide = false,
  onClose,
  children,
}: {
  label: string;
  head: React.ReactNode;
  wide?: boolean;
  onClose: () => void;
  children: React.ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  // The heading and its button stay while the content loads, so the focus does too;
  // on closing it returns to where the panel was opened.
  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    const opener = document.activeElement;
    // jsdom has no showModal; the attribute keeps the content reachable there.
    if (typeof element.showModal === "function") element.showModal();
    else element.setAttribute("open", "");
    button.current?.focus();
    return () => {
      if (typeof element.close === "function") element.close();
      if (opener instanceof HTMLElement && opener.isConnected)
        opener.focus({ preventScroll: true });
    };
  }, []);
  return (
    <dialog
      ref={dialog}
      className="sr-drawer mi-drawer"
      data-wide={wide ? "" : undefined}
      aria-label={label}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClick={(event) => {
        if (event.target === dialog.current) onClose();
      }}
    >
      <div className="mi-drawer-body">
        <header className="mi-drawer-head">
          {head}
          <button
            ref={button}
            type="button"
            className="sr-icon mi-end"
            aria-label="Schließen"
            onClick={onClose}
          >
            <X size={20} aria-hidden="true" />
          </button>
        </header>
        {children}
      </div>
    </dialog>
  );
}

export function TokenPanel({
  mint,
  nav,
  watched,
}: {
  mint: string;
  nav: MarketNavigation;
  watched: boolean;
}) {
  const { polled, kept } = useKept<MarketDetail>(
    `market-intelligence/market/${mint}`,
    30_000,
  );
  const unknown = polled.state === "error" && polled.message === "HTTP 404";
  const row = !unknown && kept?.available ? kept.market : null;
  return (
    <Drawer
      label={`Token ${mint}`}
      onClose={nav.close}
      head={
        row ? (
          <>
            <TokenBadge mint={row.mint} symbol={row.symbol} />
            <TokenName row={row} />
            <StarButton mint={row.mint} name={title(row)} watched={watched} />
            <CheckPill value={row.check} />
          </>
        ) : (
          <b className="sr-break">{shortMint(mint)}</b>
        )
      }
    >
      {unknown ? (
        <div className="ck-state" role="status">
          <strong>Token nicht erfasst.</strong> Zur Adresse{" "}
          <span className="sr-mono sr-break">{mint}</span> liegt kein Markt im
          Register vor.
        </div>
      ) : (
        <Live polled={polled} kept={kept} what="Token">
          {(data) => <Token data={data} nav={nav} />}
        </Live>
      )}
    </Drawer>
  );
}

function CopyMint({ mint }: { mint: string }) {
  const [state, setState] = useState<"idle" | "done" | "failed">("idle");
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(mint);
      setState("done");
    } catch {
      setState("failed");
    }
    setTimeout(() => setState("idle"), 2_000);
  };
  return (
    <>
      <span className="sr-mono sr-break">{mint}</span>
      <button
        type="button"
        className="mi-copy"
        onClick={copy}
        aria-label="Mint-Adresse kopieren"
      >
        {state === "done" ? (
          <Tick size={14} aria-hidden="true" />
        ) : (
          <Copy size={14} aria-hidden="true" />
        )}
      </button>
      <span role="status" className={state === "failed" ? undefined : "ck-sr"}>
        {state === "done"
          ? "Mint kopiert"
          : state === "failed"
            ? "Kopieren nicht möglich"
            : ""}
      </span>
    </>
  );
}

function Token({ data, nav }: { data: Ready; nav: MarketNavigation }) {
  const row = data.market;
  const tab = nav.tab;
  const current = (row.unknown_1h ?? 12) < 12;
  const change = row.price_change_1h ?? row.seen_change;
  return (
    <>
      <p className="mi-mint">
        <CopyMint mint={row.mint} />
        <span>
          {row.token_age_seconds === null
            ? "Alter nicht belegt"
            : `${age(row.token_age_seconds)} alt`}
        </span>
      </p>
      <section className="sr-box mi-facts">
        <div>
          <strong>
            {row.price_usd !== null
              ? price(row.price_usd, "$")
              : row.price_quote !== null
                ? price(row.price_quote, row.quote ?? "SOL")
                : "Kurs nicht belegt"}
          </strong>
          {change !== null ? (
            <b data-tone={tone(change)}>{signedShare(change)}</b>
          ) : null}
          <small>
            {row.price_at ? `Stand ${moment(row.price_at)}` : ""}
            {change !== null ? " · 1 Std." : ""}
          </small>
          <Score value={row.score} whole />
        </div>
        <div className="mi-stats">
          <Stat label="Liquidität" value={<Liquidity row={row} />} />
          <Stat
            label={current ? "Volumen 1 h" : "Volumen, zuletzt 1 h"}
            value={<Volume1h row={row} />}
          />
          <Stat
            label={current ? "Aktiv 1 h" : "Aktiv, zuletzt 1 h"}
            value={
              current ? (
                <AtLeast
                  partial={!!row.unknown_1h}
                >{`${row.active_1h}/12`}</AtLeast>
              ) : row.seen_active !== null && (row.seen_unknown ?? 12) < 12 ? (
                <AtLeast
                  partial={!!row.seen_unknown}
                >{`${row.seen_active}/12`}</AtLeast>
              ) : (
                <None why="nicht beobachtet" />
              )
            }
          />
          <Stat
            label="Händler 24 h"
            value={<People value={row.traders_24h} unknown={row.unknown_24h} />}
          />
        </div>
      </section>
      <Tabs tab={tab} onTab={nav.openTab} />
      <div
        role="tabpanel"
        id="mi-panel"
        aria-labelledby={`mi-tab-${tab}`}
        className="mi-panel"
      >
        {tab === "markt" ? <Market data={data} current={current} /> : null}
        {tab === "wallets" ? <Wallets data={data} nav={nav} /> : null}
        {tab === "sicherheit" ? <Security data={data} nav={nav} /> : null}
        {tab === "prioritaet" ? <Priority data={data} /> : null}
      </div>
      <p className="mi-foot">
        Bewertet {moment(row.evaluated_at)} Uhr · Nur Forschung, keine
        Handelsfreigabe
      </p>
    </>
  );
}

function Tabs({ tab, onTab }: { tab: Tab; onTab: (tab: Tab) => void }) {
  const list = useRef<HTMLDivElement>(null);
  return (
    <div
      ref={list}
      className="sr-seg mi-tabs"
      role="tablist"
      aria-label="Ansichten des Tokens"
      onKeyDown={(event) => {
        const step =
          event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
        if (!step) return;
        event.preventDefault();
        const at = TABS.findIndex(([key]) => key === tab);
        const next = TABS[(at + step + TABS.length) % TABS.length][0];
        onTab(next);
        list.current
          ?.querySelector<HTMLButtonElement>(`#mi-tab-${next}`)
          ?.focus();
      }}
    >
      {TABS.map(([key, text]) => (
        <button
          key={key}
          id={`mi-tab-${key}`}
          type="button"
          role="tab"
          aria-selected={tab === key}
          aria-controls="mi-panel"
          tabIndex={tab === key ? 0 : -1}
          onClick={() => onTab(key)}
        >
          {text}
        </button>
      ))}
    </div>
  );
}

// --- market -----------------------------------------------------------------------------

const WINDOWS = [
  ["5m", "5 Min."],
  ["15m", "15 Min."],
  ["1h", "1 Std."],
  ["6h", "6 Std."],
  ["24h", "24 Std."],
] as const;

function Market({ data, current }: { data: Ready; current: boolean }) {
  const row = data.market;
  const [anchor, setAnchor] = useState<Basis>(current ? "now" : "seen");
  const windows = data.detail.windows ?? {};
  const pauses = data.detail.pauses ?? {};
  const [spanText, span] = windows["1h"]?.trades
    ? ["letzten Stunde", windows["1h"]]
    : ["letzten 24 Stunden", windows["24h"]];
  const sides = span ? span.buys + span.sells : 0;
  const least = (value: number) =>
    !row.unknown_24h ? count(value) : value ? `≥ ${count(value)}` : "–";
  const seconds = (value: number | null | undefined) =>
    value === null || value === undefined ? (
      <None why="nicht belegt" />
    ) : value < 60 ? (
      `${Math.round(value)} s`
    ) : (
      age(value)
    );
  return (
    <>
      <section className="sr-box">
        {row.seen_end ? (
          <div className="mi-bar">
            <Segments
              label="Zeitbezug"
              options={
                [
                  ["now", "Bis jetzt"],
                  ["seen", "Zuletzt beobachtet"],
                ] as const
              }
              value={anchor}
              onChange={setAnchor}
            />
          </div>
        ) : null}
        <Charts row={row} anchor={anchor} />
        <Activity mint={row.mint} anchor={anchor} />
        {row.pattern && row.pattern !== "UNKNOWN" ? (
          <p className="mi-note">Handelsmuster: {word(row.pattern)}.</p>
        ) : null}
      </section>
      <section className="sr-box">
        {span && sides > 0 ? (
          <>
            <div className="mi-line mi-sides">
              <b data-tone="up">{count(span.buys)} Käufe</b>
              <b data-tone="down">{count(span.sells)} Verkäufe</b>
            </div>
            <div className="mi-split" aria-hidden="true">
              <i style={{ width: `${(span.buys / sides) * 100}%` }} />
              <i />
            </div>
            <p className="mi-foot">Anteil der belegten Trades der {spanText}</p>
          </>
        ) : (
          <p className="mi-foot">
            Zu den letzten 24 Stunden ist kein Trade aufgezeichnet.
          </p>
        )}
        {row.unknown_24h ? (
          <p className="mi-foot">
            {row.unknown_24h >= 24
              ? "In den letzten 24 Stunden wurde dieser Token nicht beobachtet. Fehlende Trades belegen keine Ruhe."
              : `${row.unknown_24h} der letzten 24 Stunden sind nicht belegt. Die Zahlen sind Mindestwerte.`}
          </p>
        ) : null}
        <div className="mi-scroll">
          <table>
            <caption className="ck-sr">Belegte Trades je Zeitraum</caption>
            <thead>
              <tr>
                {["Zeitraum", "Trades", "Käufer", "Verkäufer", "Wallets"].map(
                  (text) => (
                    <th key={text} scope="col">
                      {text}
                    </th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {WINDOWS.map(([key, text]) => {
                const w = windows[key];
                return w ? (
                  <tr key={key}>
                    <th scope="row">{text}</th>
                    <td>{least(w.trades)}</td>
                    <td>{least(w.buyers)}</td>
                    <td>{least(w.sellers)}</td>
                    <td>{least(w.wallets)}</td>
                  </tr>
                ) : null;
              })}
            </tbody>
          </table>
        </div>
        <Metric
          label="Übliche Zeit zwischen zwei Trades"
          hint="Median, nur in beobachteter Zeit"
          value={seconds(pauses.median_gap_seconds)}
        />
        <Metric
          label="Längste belegte Pause"
          value={seconds(pauses.longest_proven_seconds)}
        />
        <Metric
          label="Volumen zur Vergleichszeit"
          value={
            data.detail.volume_ratio === null ||
            data.detail.volume_ratio === undefined ? (
              <None why="zu wenige beobachtete Vergleichsstunden" />
            ) : (
              signedShare(data.detail.volume_ratio - 1)
            )
          }
        />
        <Metric
          label="Volumen je Liquidität, 24 Std."
          value={
            data.detail.turnover_24h == null ? (
              <None why="nicht belegt" />
            ) : (
              `${data.detail.turnover_24h.toLocaleString("de-DE", { maximumFractionDigits: 1 })}-fach`
            )
          }
        />
        <Metric
          label="Volumen in den drei stärksten Intervallen"
          value={
            data.detail.top3_share == null ? (
              <None why="zu wenig belegter Handel" />
            ) : (
              share(data.detail.top3_share)
            )
          }
        />
      </section>
      <section className="sr-box">
        <h3>Herkunft und Zeiten</h3>
        <Metric
          label="Token erstellt"
          hint={
            data.times.token_created_basis
              ? word(data.times.token_created_basis)
              : undefined
          }
          value={
            data.times.token_created_at
              ? moment(data.times.token_created_at)
              : "nicht belegt"
          }
        />
        <Metric
          label="Pool erstellt"
          value={
            data.times.pool_created_at
              ? moment(data.times.pool_created_at)
              : row.venue === "CURVE"
                ? "noch in der Kurve"
                : "nicht belegt"
          }
        />
        <Metric
          label="Im Register seit"
          value={moment(data.times.first_seen_at)}
        />
        <Metric
          label="Zuletzt beobachtet"
          value={moment(data.times.last_observed_at)}
        />
        <Metric label="Letzter Trade" value={moment(row.last_trade_at)} />
        <Metric
          label="Liquidität abgelesen"
          hint={
            data.detail.liquidity_basis
              ? word(data.detail.liquidity_basis)
              : undefined
          }
          value={moment(row.liquidity_at)}
        />
        <Metric
          label="Quellen"
          value={data.origins.map((o) => o.text).join(", ") || "unbekannt"}
        />
        {data.pools.length > 0 ? (
          <div className="mi-scroll">
            <table>
              <caption className="ck-sr">Bekannte Pools</caption>
              <thead>
                <tr>
                  <th scope="col">Pool</th>
                  <th scope="col">Handelsplatz</th>
                  <th scope="col">Erstellt</th>
                  <th scope="col">Liquidität</th>
                </tr>
              </thead>
              <tbody>
                {data.pools.map((pool) => (
                  <tr key={pool.pool}>
                    <td className="sr-mono" title={pool.pool}>
                      {shortMint(pool.pool)}
                    </td>
                    <td>{venueText(pool.venue)}</td>
                    <td>
                      {pool.created_at ? moment(pool.created_at) : "offen"}
                    </td>
                    <td>
                      {amount(pool.liquidity_usd, null) ?? (
                        <None why="in USD nicht belegt" />
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}
      </section>
    </>
  );
}

// --- wallets ----------------------------------------------------------------------------

const walletHref = (address: string, back: string) =>
  `/solana/wallets?wallet=${address}&zurueck=${encodeURIComponent(back)}`;

function Groups({ groups, nav }: { groups: Group[]; nav: MarketNavigation }) {
  if (groups.length === 0)
    return (
      <p className="mi-foot">
        Keine Gruppe wiederholt gemeinsam handelnder Wallets in diesem Token.
      </p>
    );
  return (
    <>
      {groups.map((group) => (
        <details key={group.hint_key} className="mi-more">
          <summary>
            {group.here.length} von {group.size ?? group.here.length} Wallets{" "}
            {word(group.kind)}
            {group.strength ? ` · ${group.strength}-mal belegt` : ""}
          </summary>
          <p className="mi-foot">
            Statistischer Hinweis, kein Beleg für denselben Eigentümer.
            {typeof group.counter === "string" ? ` ${group.counter}` : ""}
          </p>
          <ul className="mi-list">
            {group.here.map((address) => (
              <li key={address}>
                <Link
                  className="sr-mono sr-break"
                  href={walletHref(address, nav.href)}
                >
                  {address}
                </Link>
              </li>
            ))}
          </ul>
        </details>
      ))}
    </>
  );
}

function Wallets({ data, nav }: { data: Ready; nav: MarketNavigation }) {
  const mint = data.market.mint;
  const { polled, kept } = useKept<MarketWallets>(
    `market-intelligence/market/${mint}/wallets`,
    60_000,
  );
  return (
    <>
      <Live polled={polled} kept={kept} what="Wallets">
        {(found) => (
          <section className="sr-box">
            <div className="mi-stats">
              <Stat label="Handelnde Wallets" value={count(found.wallets)} />
              <Stat label="Belegte Trades" value={count(found.trades)} />
              <Stat
                label="Beobachtete Wallets ★"
                value={count(found.items.filter((w) => w.observed).length)}
              />
              <Stat
                label="Voneinander unabhängig, 24 h"
                value={
                  <People
                    value={data.detail.independent_24h ?? null}
                    unknown={data.market.unknown_24h}
                  />
                }
              />
            </div>
            {found.items.length === 0 ? (
              <p className="mi-foot">
                Zu diesem Token ist kein einzelner Trade aufgezeichnet.
                Kontostände von Pools belegen keinen Händler.
              </p>
            ) : (
              <div className="mi-scroll">
                <table>
                  <caption className="ck-sr">Handelnde Wallets</caption>
                  <thead>
                    <tr>
                      <th scope="col">Wallet</th>
                      <th scope="col">Käufe</th>
                      <th scope="col">Verkäufe</th>
                      <th scope="col">Volumen</th>
                      <th scope="col">Zuletzt</th>
                      <th scope="col">Stand</th>
                    </tr>
                  </thead>
                  <tbody>
                    {found.items.map((w) => (
                      <tr key={w.wallet}>
                        <th scope="row">
                          {w.observed ? (
                            <span title="Auf der Beobachtungsliste">
                              ★<span className="ck-sr"> beobachtet</span>{" "}
                            </span>
                          ) : null}
                          <Link
                            className="sr-mono"
                            href={walletHref(w.wallet, nav.href)}
                            title={w.wallet}
                          >
                            {shortMint(w.wallet)}
                          </Link>
                        </th>
                        <td>{count(w.buys)}</td>
                        <td>{count(w.sells)}</td>
                        <td>{sols(w.volume)}</td>
                        <td>{moment(w.last_at)}</td>
                        <td>
                          {[
                            w.is_creator ? "Creator" : null,
                            w.watch_state
                              ? word(w.watch_state)
                              : "noch nicht bewertet",
                            w.automated ? "wirkt automatisiert" : null,
                            w.groups.length ? "in einer Gruppe" : null,
                            w.positions_closed
                              ? `${w.positions_closed} abgeschlossene Positionen`
                              : null,
                            ...w.noted.map((n) => `vorgemerkt: ${n}`),
                          ]
                            .filter(Boolean)
                            .join(" · ")}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <p className="mi-foot">
              {found.shown < found.wallets
                ? `Gezeigt werden ${count(found.shown)} von ${count(found.wallets)} Wallets, beobachtete zuerst. `
                : ""}
              Alle Trades stammen aus der Datenbank der Wallet Intelligence.
            </p>
          </section>
        )}
      </Live>
      <section className="sr-box">
        <h3>Gruppen</h3>
        <Groups groups={data.detail.groups ?? []} nav={nav} />
        {data.creator ? (
          <Metric
            label="Creator"
            hint={`${word(data.creator.basis)} · ${count(data.creator.markets)} erfasste Token`}
            value={
              <Link
                className="sr-mono"
                href={walletHref(data.creator.address, nav.href)}
                title={data.creator.address}
              >
                {shortMint(data.creator.address)}
              </Link>
            }
          />
        ) : (
          <Metric label="Creator" value="nicht belegt" />
        )}
      </section>
    </>
  );
}

// --- security -----------------------------------------------------------------------------

const LEVEL: Record<RiskItem["level"], [string, string]> = {
  STRONG: ["Auffällig", "bad"],
  HINT: ["Hinweis", "warn"],
  NONE: ["Unauffällig", "good"],
  UNKNOWN: ["Nicht belegt", "none"],
};
const LEVELS = Object.keys(LEVEL) as RiskItem["level"][];

function riskValue(item: RiskItem): string | null {
  const value = item.value;
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.length ? value.join(", ") : "keine";
  if (typeof value !== "number") return null;
  if (item.key === "TURNOVER")
    return `${value.toLocaleString("de-DE", { maximumFractionDigits: 1 })}-fach`;
  if (["JOINT_GROUP", "POOL_SPREAD"].includes(item.key)) return count(value);
  return share(value);
}

function Security({ data, nav }: { data: Ready; nav: MarketNavigation }) {
  const items = data.detail.risk?.items ?? [];
  const status = data.security.valid
    ? "Alle Pflichtprüfungen bestanden."
    : data.security.status === "FAIL"
      ? "Mindestens eine Pflichtprüfung ist nicht bestanden."
      : `Sicherheit nicht belegt: ${word(data.security.reason)}.`;
  return (
    <section className="sr-box">
      <div className="mi-line">
        <h2>Sicherheitsprüfung</h2>
        <CheckPill value={data.market.check} />
      </div>
      <p className="mi-note" data-tone={data.security.valid ? "good" : "warn"}>
        {status}{" "}
        {data.security.known_at
          ? `Geprüft ${moment(data.security.known_at)} Uhr; ein Ergebnis gilt 15 Minuten.`
          : "Fehlende Angaben gelten nicht als bestanden."}
      </p>
      <ul className="mi-risks">
        {[...items]
          .sort((a, b) => LEVELS.indexOf(a.level) - LEVELS.indexOf(b.level))
          .map((item) => {
            const [text, tint] = LEVEL[item.level];
            const value = riskValue(item);
            return (
              <li key={item.key}>
                <div className="mi-line">
                  <b>{item.name}</b>
                  <span className="mi-pill" data-tone={tint}>
                    {text}
                  </span>
                </div>
                <p>
                  {value ? <strong>{value}</strong> : null}
                  {value ? " · " : ""}
                  {item.evidence}
                  {item.wallet && isAddress(item.wallet) ? (
                    <>
                      {" · "}
                      <Link
                        className="sr-mono"
                        href={walletHref(item.wallet, nav.href)}
                      >
                        {shortMint(item.wallet)}
                      </Link>
                    </>
                  ) : null}
                </p>
                {item.level === "STRONG" || item.level === "HINT" ? (
                  <small>Dagegen spricht: {item.counter}</small>
                ) : null}
              </li>
            );
          })}
      </ul>
      <p className="mi-foot">
        Auffälligkeiten sind Messwerte, keine Vorwürfe gegen Personen. Eine hohe
        Priorität hebt keine Warnung auf.
      </p>
    </section>
  );
}

// --- priority -----------------------------------------------------------------------------

const PART_COLOR: Record<string, string> = {
  liquidity: "#2563eb",
  steadiness: "#0a9478",
  volume: "#8a5bd8",
  participants: "#e8912a",
  wallets: "#d2527f",
  stability: "#5b6b86",
  coverage: "#2563eb",
};

function PartNote({ part }: { part: ScorePart }) {
  if (part.status === "OK") return null;
  const reason = part.inputs.reason;
  return (
    <small>
      {part.status === "MISSING" ? "Keine Punkte: " : "Nur teilweise: "}
      {typeof reason === "string" ? word(reason) : "nicht lückenlos beobachtet"}
    </small>
  );
}

function Priority({ data }: { data: Ready }) {
  const row = data.market;
  const parts = data.detail.score ?? [];
  const history = [...data.history].reverse();
  return (
    <>
      <section className="sr-box">
        <div className="mi-line">
          <h2>Beobachtungspriorität</h2>
          <Score value={row.score} whole />
        </div>
        {parts.map((part) => (
          <div key={part.key} className="mi-part">
            <div className="mi-line">
              <span>{part.name}</span>
              <b>
                {part.points.toLocaleString("de-DE", {
                  maximumFractionDigits: 1,
                })}{" "}
                / {part.max}
              </b>
            </div>
            <Track
              part={part.points}
              whole={part.max}
              color={PART_COLOR[part.key] ?? "#2563eb"}
            />
            <PartNote part={part} />
          </div>
        ))}
        {parts.length === 0 ? (
          <p className="mi-foot">Dieser Markt wurde noch nicht bewertet.</p>
        ) : (
          <p className="mi-note">
            {row.check === "PASSED"
              ? "Die Sicherheitsprüfung ist bestanden. "
              : "Die Sicherheitsprüfung ist offen, abgelaufen oder enthält eine Warnung. Dieser Markt ist von der Top 3 ausgeschlossen. "}
            {row.score_possible !== null && row.score_possible < 100
              ? `Belegbar waren ${Math.round(row.score_possible)} der 100 Punkte; Fehlendes zählt null und wird nicht hochgerechnet. `
              : ""}
            Die Punkte messen keine Rendite.
          </p>
        )}
        <Metric label="Datenqualität" value={word(row.data_quality)} />
        <Metric
          label="Wirtschaftlich auswertbar"
          value={word(row.evaluability)}
        />
        <Metric
          label="Bedarf an weiterer Beobachtung"
          value={word(row.observation_need)}
        />
        <Metric
          label="Beobachtungsstufe"
          hint={
            data.times.stage_since
              ? `seit ${moment(data.times.stage_since)}`
              : undefined
          }
          value={word(row.stage)}
        />
      </section>
      <section className="sr-box">
        <h3>Verlauf der Bewertung</h3>
        {history.length === 0 ? (
          <p className="mi-foot">Noch kein Eintrag.</p>
        ) : (
          <div className="mi-scroll">
            <table>
              <thead>
                <tr>
                  <th scope="col">Gültig ab</th>
                  <th scope="col">Zuletzt bestätigt</th>
                  <th scope="col">Punkte</th>
                  <th scope="col">Belegbar</th>
                  <th scope="col">Sicherheit</th>
                </tr>
              </thead>
              <tbody>
                {[...history].reverse().map((h) => (
                  <tr key={h.as_of}>
                    <td>{moment(h.as_of)}</td>
                    <td>{moment(h.confirmed_at ?? h.as_of)}</td>
                    <td>
                      <b>{h.score === null ? "–" : Math.round(h.score)}</b>
                    </td>
                    <td>{count(h.possible)}</td>
                    <td>
                      {h.security === "UNKNOWN"
                        ? "nicht belegt"
                        : word(h.security)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {data.decisions.length > 0 ? (
          <ul className="mi-list">
            {data.decisions.slice(0, 10).map((d) => (
              <li key={`${d.at}${d.kind}${d.after}`}>
                {moment(d.at)}: {d.kind === "STAGE" ? word(d.after) : d.after},{" "}
                {d.text}
              </li>
            ))}
          </ul>
        ) : null}
      </section>
      <section className="sr-box">
        <h3>Strategieforschung zu diesem Token</h3>
        <div className="mi-scroll">
          <table>
            <thead>
              <tr>
                <th scope="col">Ansatz</th>
                <th scope="col">Signale</th>
                <th scope="col">Sicherheit belegt</th>
                <th scope="col">Bewertbar</th>
              </tr>
            </thead>
            <tbody>
              {data.strategies.variants.map((v) => (
                <tr key={v.variant}>
                  <th scope="row">{v.name}</th>
                  <td>{count(v.signals)}</td>
                  <td>{count(v.checked)}</td>
                  <td>{count(v.priced)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="mi-foot">
          Hypothetische Auswertung mit unveränderten Regeln.{" "}
          <Link
            href={`/solana/strategy-research?panel=signals:A2&token=${row.mint}`}
          >
            Signale in Strategy Research öffnen →
          </Link>{" "}
          <Link href={signalsHref({ q: row.mint })}>
            Signale in Signal Intelligence öffnen →
          </Link>
        </p>
      </section>
    </>
  );
}
