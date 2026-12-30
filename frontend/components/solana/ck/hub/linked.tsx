"use client";
import { useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Search } from "lucide-react";
import { num, short } from "@/lib/cockpit";
import {
  decimal,
  signalsHref,
  STATES,
  STRATEGIES,
  STRATEGY,
  tokenName,
  type StrategyId,
} from "@/lib/signals";
import { isSolanaAddress } from "@/lib/solana";
import {
  dayTime,
  HREF,
  hubPath,
  type Groups,
  type MarketLinks,
  type Relation,
  type SignalLinks,
  type WalletLinks,
} from "@/lib/intelligence";
import { StateBadge, StrategyMark, useLive } from "../signals/parts";
import { Shown, Source } from "./parts";

// The threads between a market, its wallets and its signals, in every direction.

const walletHref = (address: string, back?: string) =>
  `${HREF.wallets}?wallet=${address}${back ? `&zurueck=${encodeURIComponent(back)}` : ""}`;
const marketHref = (mint: string) => `${HREF.markets}?token=${mint}`;

function ByStrategy({
  data,
  filter,
}: {
  data: SignalLinks;
  filter: Record<string, string>;
}) {
  const kinds = STRATEGIES.filter((id) => data.by[id]);
  return (
    <ul className="hb-by">
      {kinds.map((id: StrategyId) => {
        const states = Object.entries(data.by[id] ?? {});
        const all = states.reduce((sum, [, n]) => sum + n, 0);
        return (
          <li key={id}>
            <Link href={signalsHref({ ...filter, strategy: id })}>
              <StrategyMark id={id} /> {STRATEGY[id].name}: <b>{num(all)}</b>
            </Link>
            <small>
              {states
                .map(([key, n]) => `${STATES[key] ?? key} ${num(n)}`)
                .join(", ")}
            </small>
          </li>
        );
      })}
    </ul>
  );
}

function SignalList({
  data,
  filter,
  token,
}: {
  data: SignalLinks;
  filter: Record<string, string>;
  token: boolean;
}) {
  if (data.total === 0)
    return <div className="sr-empty">Kein Signalkandidat aufgezeichnet.</div>;
  return (
    <>
      <ByStrategy data={data} filter={filter} />
      <ul className="hb-signals">
        {data.items.slice(0, 8).map((item) => (
          <li key={item.key}>
            <Link href={signalsHref({ signal: item.key })}>
              {dayTime(item.signal_at)}
              {token ? ` · ${tokenName(item)}` : ""}
            </Link>
            <StrategyMark id={item.strategy} />
            <StateBadge column={item.column} text={item.state_name} />
            <small>
              Score {decimal(item.score)}. {item.reason_text}
            </small>
          </li>
        ))}
      </ul>
      <p>
        <Link href={signalsHref(filter)}>
          Alle {num(data.total)} Signale im Archiv →
        </Link>
      </p>
    </>
  );
}

export function MarketSignals({ mint }: { mint: string }) {
  const polled = useLive<MarketLinks>(hubPath(`market/${mint}`));
  const back = `${marketHref(mint)}&reiter=prioritaet`;
  return (
    <section className="sr-box hb">
      <h3>Signale zu diesem Token</h3>
      <Shown polled={polled} what="Signale">
        {(links) => (
          <Source part={links.signals} what="Signale">
            {(data) => (
              <>
                <SignalList data={data} filter={{ q: mint }} token={false} />
                {data.wallets?.length ? (
                  <>
                    <h3>Wallets in diesen Signalen</h3>
                    <ul className="hb-by">
                      {data.wallets.map((wallet) => (
                        <li key={wallet.address}>
                          <Link
                            className="sr-mono"
                            title={wallet.address}
                            href={walletHref(wallet.address, back)}
                          >
                            {short(wallet.address)}
                          </Link>
                          <small>{num(wallet.signals)} Signale</small>
                        </li>
                      ))}
                    </ul>
                  </>
                ) : null}
              </>
            )}
          </Source>
        )}
      </Shown>
    </section>
  );
}

export function WalletThreads({ address }: { address: string }) {
  const polled = useLive<WalletLinks>(hubPath(`wallet/${address}`));
  return (
    <section className="sr hb" aria-label="Signale, Märkte und Verbindungen">
      <Shown polled={polled} what="Verknüpfungen">
        {(links) => (
          <div className="hb-row">
            <div>
              <h3>Signale mit dieser Wallet</h3>
              <Source part={links.signals} what="Signale">
                {(data) => (
                  <SignalList data={data} filter={{ wallet: address }} token />
                )}
              </Source>
              <p className="sr-muted">
                Strategie C verwendet nicht, wer handelt; dort zählt keine
                Wallet.
              </p>
            </div>
            <div>
              <h3>Beobachtete Märkte</h3>
              <Source part={links.markets} what="Märkte">
                {(data) =>
                  data.items.length === 0 ? (
                    <div className="sr-empty">Kein Trade aufgezeichnet.</div>
                  ) : (
                    <>
                      <ul className="hb-by">
                        {data.items.map((item) => (
                          <li key={item.mint}>
                            <Link
                              href={marketHref(item.mint)}
                              title={item.mint}
                            >
                              {tokenName(item)}
                            </Link>
                            <small>
                              {num(item.buys)} Käufe, {num(item.sells)}{" "}
                              Verkäufe, zuletzt {dayTime(item.last_at)}
                            </small>
                          </li>
                        ))}
                      </ul>
                      <p>
                        <Link href={`${HREF.markets}?wallet=${address}`}>
                          Alle {num(data.total)} Märkte in Market Intelligence →
                        </Link>
                      </p>
                    </>
                  )
                }
              </Source>
              <h3>Verbindungen zu anderen Wallets</h3>
              <Source part={links.relations} what="Verbindungen">
                {(data) =>
                  data.items.length === 0 ? (
                    <div className="sr-empty">
                      Kein Hinweis aufgezeichnet. Das ist keine Entwarnung.
                    </div>
                  ) : (
                    <>
                      {data.items.map((item) => (
                        <RelationNote key={item.key} item={item} />
                      ))}
                    </>
                  )
                }
              </Source>
            </div>
          </div>
        )}
      </Shown>
    </section>
  );
}

const KIND: Record<string, string> = {
  SAME_SLOT_BUYS: "Käufe im selben Block",
};
const CATEGORY: Record<string, string> = {
  STATISTICAL: "statistischer Hinweis",
  MEASURED: "gemessen",
  HYPOTHESIS: "Hypothese",
};

function RelationNote({ item }: { item: Relation }) {
  return (
    <p>
      <b>{KIND[item.kind] ?? item.kind}</b> (
      {CATEGORY[item.category] ?? item.category}): {num(item.member_count)}{" "}
      Wallets, {num(item.mints.length)} Märkte
      {item.current ? "" : ", nicht mehr aktuell"}.
      {item.counter ? <small>Dagegen spricht: {item.counter}</small> : null}
    </p>
  );
}

// The largest group of wallets that bought in the same blocks, with what supports the
// suspicion and what speaks against it. It is a statistical hint, no accusation.
export function ConspicuousGroup() {
  const polled = useLive<Groups>(hubPath("groups"));
  const [all, setAll] = useState(false);
  return (
    <section
      id="gruppe"
      className="sr sr-box hb"
      aria-labelledby="hb-group-title"
    >
      <header>
        <h2 id="hb-group-title">Größte auffällige Wallet-Gruppe</h2>
      </header>
      <Shown polled={polled} what="Wallet-Gruppe">
        {(part) => (
          <Source part={part} what="Wallet-Gruppe">
            {({ group, members, history, signals_missing }) => {
              if (!group)
                return (
                  <div className="sr-empty">
                    Kein aktueller Hinweis auf eine Gruppe. Das ist keine
                    Entwarnung.
                  </div>
                );
              const first = members.slice(0, all ? undefined : 8);
              return (
                <>
                  <p>
                    <b>{num(group.member_count)} Wallets</b> kauften wiederholt
                    im selben Block, in {num(group.mints.length)} verschiedenen
                    Märkten. Stand {dayTime(group.last_seen_at)}.
                  </p>
                  <p>Dagegen spricht: {group.counter}</p>
                  <p className="sr-muted">
                    Statistischer Hinweis, kein Nachweis einer gemeinsamen
                    Person oder einer Absprache. Wo unabhängige Käufer gezählt
                    werden, gilt die Gruppe ab dem ersten Hinweis als ein
                    Käufer. Regel: {group.rule}.
                  </p>
                  {history.length > 1 ? (
                    <p>
                      Entwicklung:{" "}
                      {history
                        .map(
                          (x) =>
                            `${num(x.members)} seit ${dayTime(x.first_seen_at)}`,
                        )
                        .join(" · ")}
                    </p>
                  ) : null}
                  <div className="ck-table-wrap ck-stacked">
                    <table>
                      <thead>
                        <tr>
                          <th scope="col">Wallet</th>
                          <th scope="col" className="ck-num">
                            Käufe
                          </th>
                          <th scope="col" className="ck-num">
                            Verkäufe
                          </th>
                          <th scope="col" className="ck-num">
                            Märkte
                          </th>
                          <th scope="col" className="ck-num">
                            Signale
                          </th>
                          <th scope="col">Letzter Trade</th>
                        </tr>
                      </thead>
                      <tbody>
                        {first.map((row) => (
                          <tr key={row.address}>
                            <td data-label="Wallet">
                              <Link
                                className="sr-mono"
                                title={row.address}
                                href={walletHref(row.address)}
                              >
                                {short(row.address)}
                              </Link>
                            </td>
                            <td data-label="Käufe" className="ck-num">
                              {num(row.buys)}
                            </td>
                            <td data-label="Verkäufe" className="ck-num">
                              {num(row.sells)}
                            </td>
                            <td data-label="Märkte" className="ck-num">
                              {num(row.markets)}
                            </td>
                            <td data-label="Signale" className="ck-num">
                              {row.signals === null ? (
                                "–"
                              ) : (
                                <Link
                                  href={signalsHref({ wallet: row.address })}
                                >
                                  {num(row.signals)}
                                </Link>
                              )}
                            </td>
                            <td data-label="Letzter Trade">
                              {dayTime(row.last_trade_at)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {members.length > 8 ? (
                    <button
                      type="button"
                      aria-expanded={all}
                      onClick={() => setAll(!all)}
                    >
                      {all ? "Weniger zeigen" : `Alle ${num(members.length)}`}
                    </button>
                  ) : null}
                  {signals_missing ? (
                    <p className="sr-muted" role="status">
                      Die Zahl der Signale fehlt: der Signalspeicher ist nicht
                      lesbar.
                    </p>
                  ) : null}
                </>
              );
            }}
          </Source>
        )}
      </Shown>
    </section>
  );
}

// One field for both questions: what is known about a wallet, and who traded a token.
export function WalletFinder({
  onWallet,
}: {
  onWallet: (address: string) => void;
}) {
  const router = useRouter();
  const [text, setText] = useState("");
  const [wrong, setWrong] = useState(false);
  const go = (act: (address: string) => void) => {
    const address = text.trim();
    setWrong(!isSolanaAddress(address));
    if (isSolanaAddress(address)) act(address);
  };
  return (
    <form
      className="sr sr-box hb hb-find"
      role="search"
      aria-label="Wallet oder Token suchen"
      onSubmit={(event) => {
        event.preventDefault();
        go(onWallet);
      }}
    >
      <label className="si-search">
        <Search size={15} aria-hidden="true" />
        <input
          type="search"
          value={text}
          maxLength={44}
          spellCheck={false}
          autoComplete="off"
          placeholder="Wallet-Adresse oder Token-Mint"
          aria-label="Wallet-Adresse oder Token-Mint"
          aria-invalid={wrong}
          aria-describedby={wrong ? "hb-find-error" : undefined}
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <button type="submit">Wallet öffnen</button>
      <button
        type="button"
        onClick={() =>
          go((mint) => router.push(`${marketHref(mint)}&reiter=wallets`))
        }
      >
        Wallets dieses Tokens
      </button>
      {wrong ? (
        <p id="hb-find-error" role="alert">
          Bitte die vollständige Adresse eingeben (32 bis 44 Base58-Zeichen).
        </p>
      ) : null}
    </form>
  );
}
