"use client";
import type { ReactNode } from "react";
import { duration, num, when } from "@/lib/cockpit";
import {
  code,
  researchPath,
  SERIES,
  share,
  signed,
  signedShare,
  sol,
  type SignalDetail,
  type SignalRow,
  type Signals,
} from "@/lib/strategy";
import { useRead } from "../shell";
import type { Navigation } from "./area";
import {
  Box,
  Dot,
  Kept,
  Metric,
  Money,
  Pager,
  Segments,
  TokenButton,
  WalletButton,
} from "./parts";

const PAGE = 25;
const VARIANTS = [
  ["A2", "Nachahmung"],
  ["B3_60", "Konsens"],
  ["C", "Muster"],
  ["M", "Basis"],
] as const;
const SHOW = [
  ["all", "Alle"],
  ["counted", "Gewertet"],
  ["excluded", "Ausgeschlossen"],
  ["open", "Offen"],
  ["unknown", "Unbekannt"],
] as const;

function useSignals(
  nav: Navigation,
  variant: string,
  show: string,
  limit = PAGE,
) {
  const offset = Number(nav.extra("seite")) || 0;
  const token = nav.extra("token");
  const found = useRead<Signals>(
    researchPath("signals", nav.filters, {
      variant,
      show,
      token,
      offset: String(offset),
      limit: String(limit),
    }),
  );
  return { found, offset, token };
}

export function SignalsView({
  variant,
  nav,
}: {
  variant: string;
  nav: Navigation;
}) {
  const wanted = nav.extra("anzeige");
  const show = SHOW.some(([key]) => key === wanted) ? wanted : "all";
  const { found, offset, token } = useSignals(nav, variant, show);
  const reopen = (next: string, extra: Record<string, string>) =>
    nav.open(`signals:${next}`, {
      ...(show === "all" ? {} : { anzeige: show }),
      ...(token ? { token } : {}),
      ...extra,
    });
  const known = VARIANTS.some(([key]) => key === variant);
  return (
    <>
      <div className="sr-tools">
        <Segments
          label="Strategie"
          value={variant}
          options={known ? VARIANTS : [...VARIANTS, [variant, variant]]}
          onChange={(next) => reopen(next, {})}
        />
        <label className="sr-select">
          Anzeige
          <select
            value={show}
            onChange={(event) =>
              nav.set({
                anzeige: event.target.value === "all" ? "" : event.target.value,
                seite: "",
              })
            }
          >
            {SHOW.map(([key, text]) => (
              <option key={key} value={key}>
                {text}
              </option>
            ))}
          </select>
        </label>
        {token ? (
          <button
            type="button"
            onClick={() => nav.set({ token: "", seite: "" })}
          >
            Token-Filter aufheben
          </button>
        ) : null}
      </div>
      <Kept polled={found} what="Signalprotokoll">
        {(data) => (
          <Box title={`${num(data.total)} Ereignisse`}>
            {data.rows.length === 0 ? (
              <p className="sr-empty">Kein Ereignis für diese Auswahl.</p>
            ) : (
              <div
                className="sr-scroll"
                tabIndex={0}
                aria-label="Signalprotokoll"
              >
                <table>
                  <caption className="ck-sr">Signale, neueste zuerst</caption>
                  <thead>
                    <tr>
                      <th scope="col">Zeit</th>
                      <th scope="col">Token</th>
                      <th scope="col">Ergebnis</th>
                      <th scope="col">Netto SOL</th>
                      <th scope="col">Sicherheit</th>
                      <th scope="col">Liquidität SOL</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.rows.map((r) => (
                      <tr
                        key={r.key}
                        onClick={() => nav.open(`signal:${r.key}`)}
                      >
                        <th scope="row">
                          <button
                            type="button"
                            onClick={(event) => {
                              event.stopPropagation();
                              nav.open(`signal:${r.key}`);
                            }}
                          >
                            {when(r.signal_at)}
                          </button>
                        </th>
                        <td className="sr-mono">
                          {r.mint.slice(0, 4)}…{r.mint.slice(-4)}
                        </td>
                        <td>{data.reasons[r.reason] ?? r.reason}</td>
                        <td>
                          <Money value={r.net} digits={5} />
                        </td>
                        <td>{code(r.security)}</td>
                        <td>{sol(r.liquidity, 2)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <Pager
              offset={offset}
              limit={PAGE}
              total={data.total}
              onChange={(next) => nav.set({ seite: next ? String(next) : "" })}
            />
          </Box>
        )}
      </Kept>
    </>
  );
}

// --- one signal --------------------------------------------------------------------------------

export function SignalView({ id, nav }: { id: string; nav: Navigation }) {
  const found = useRead<SignalDetail>(
    researchPath(`signal/${id}`, nav.filters),
  );
  return (
    <Kept polled={found} what="Signal">
      {(r) => (
        <>
          <button
            type="button"
            onClick={() => nav.open(`signals:${r.variant}`)}
          >
            ← Signalprotokoll
          </button>
          <Box
            title="Ergebnis"
            aside={
              <span className="sr-badge">
                {r.phase === "FORWARD" ? "Vorwärtsprüfung" : "Entwicklung"}
              </span>
            }
          >
            <Metric
              label={r.reasons[r.reason] ?? r.reason}
              value={<Money value={r.net} digits={5} />}
            />
            {r.costs ? <CostLines costs={r.costs} /> : null}
            {r.worst_case_net !== null ? (
              <div className="sr-note">
                Ausstieg nicht belegt. Als Totalverlust gerechnet:{" "}
                {signed(r.worst_case_net, 4)} SOL.
              </div>
            ) : null}
          </Box>
          <Box title="Zeitablauf">
            <Metric label="Auslöser auf der Chain" value={when(r.signal_at)} />
            <Metric
              label="Uns bekannt"
              hint={`${num(r.detection_seconds)} s später`}
              value={when(r.known_at)}
            />
            <Metric
              label="Hypothetischer Einstieg"
              hint={r.entry_basis ? code(r.entry_basis) : undefined}
              value={
                r.entry_at
                  ? `${when(r.entry_at)} · ${r.entry_price ?? "–"} SOL`
                  : "nicht belegt"
              }
            />
            <Metric
              label="Hypothetischer Ausstieg"
              hint={r.exit_trigger ? code(r.exit_trigger) : undefined}
              value={
                r.exit_at
                  ? `${when(r.exit_at)} · ${r.exit_prices.filter(Boolean).join(" / ")} SOL`
                  : "nicht belegt"
              }
            />
            {r.path ? (
              <Metric
                label="Bester und schlechtester Stand danach"
                hint="nur rückblickend"
                value={`${signedShare(r.path.mfe)} / ${signedShare(r.path.mae)}`}
              />
            ) : null}
          </Box>
          <Box title="Auslöser und Marktlage davor">
            <Metric
              label="Token"
              value={
                <TokenButton
                  mint={r.mint}
                  onOpen={(mint) =>
                    nav.open(`signals:${r.variant}`, { token: mint })
                  }
                />
              }
            />
            {r.pattern ? <Metric label="Muster" value={r.pattern} /> : null}
            <Metric
              label="Sicherheit"
              hint={
                code(String(r.security_detail?.reason ?? "")) === "unbekannt"
                  ? undefined
                  : code(String(r.security_detail?.reason))
              }
              value={code(r.security)}
            />
            <Metric
              label="Markt"
              value={`${code(r.market_kind)} · ${code(r.market_phase)}`}
            />
            <Metric label="Liquidität" value={`${sol(r.liquidity, 2)} SOL`} />
            <Metric label="Tokenalter" value={duration(r.token_age)} />
            <MarketFacts features={r.features} />
          </Box>
          {r.wallets.length ? <WalletsOf row={r} nav={nav} /> : null}
          <Box title="Dieselbe Lage in den anderen Ansätzen">
            {r.others.map((o) => (
              <Metric
                key={o.variant}
                label={
                  <>
                    <Dot id={o.strategy} /> {SERIES[o.strategy].name}
                  </>
                }
                hint={
                  o.signal && o.seconds_apart
                    ? `${num(o.seconds_apart)} s versetzt`
                    : undefined
                }
                value={
                  !o.signal ? (
                    "Kein Signal"
                  ) : (
                    <button
                      type="button"
                      className="sr-link"
                      onClick={() => nav.open(`signal:${o.key}`)}
                    >
                      {o.status === "counted"
                        ? `${signed(o.net, 5)} SOL`
                        : (r.reasons[o.reason ?? ""] ?? "nicht bewertet")}
                    </button>
                  )
                }
              />
            ))}
          </Box>
        </>
      )}
    </Kept>
  );
}

function CostLines({ costs }: { costs: NonNullable<SignalRow["costs"]> }) {
  return (
    <>
      <Metric label="Brutto" value={<Money value={costs.gross} digits={5} />} />
      {(
        [
          ["Handelsgebühren", costs.trading],
          ["Netzwerkgebühren", costs.network],
          ["Prioritätsgebühren", costs.priority],
          ["Slippage (Annahme)", costs.slippage],
          ["Preiswirkung", costs.impact],
        ] as const
      ).map(([label, value]) => (
        <Metric key={label} label={label} value={signed(-value, 5)} />
      ))}
    </>
  );
}

const FACTS: [string, string, (v: number) => ReactNode][] = [
  ["return_60", "Kursänderung in 60 s", (v) => signedShare(v)],
  ["from_high", "Abstand zum Hoch", (v) => signedShare(v)],
  ["buyers_60", "Käufer in 60 s", (v) => num(v)],
  ["new_buyers_60", "davon neu", (v) => num(v)],
  ["buys_60", "Käufe in 60 s", (v) => num(v)],
  ["sells_60", "Verkäufe in 60 s", (v) => num(v)],
  ["net_60", "Nettozufluss in 60 s (SOL)", (v) => signed(v)],
  ["top_buyer_share", "Anteil des größten Käufers", (v) => share(v)],
];

function MarketFacts({ features }: { features: Record<string, unknown> }) {
  return (
    <>
      {FACTS.map(([key, label, format]) => {
        const value = features[key];
        return (
          <Metric
            key={key}
            label={label}
            value={typeof value === "number" ? format(value) : "–"}
          />
        );
      })}
      {features.window_proven === false ? (
        <p className="sr-muted">
          Das Zeitfenster davor ist nicht lückenlos aufgezeichnet. Die Werte
          zählen nur gesehene Trades.
        </p>
      ) : null}
    </>
  );
}

function WalletsOf({ row, nav }: { row: SignalRow; nav: Navigation }) {
  const c = row.consensus;
  return (
    <Box title={row.wallets.length > 1 ? "Beteiligte Wallets" : "Wallet"}>
      {row.wallets.map((w, index) => (
        <Metric
          key={`${w.address}-${index}`}
          label={
            <>
              {row.wallets.length > 1 ? `${index + 1}. ` : ""}
              <WalletButton
                address={w.address}
                onOpen={(address) => nav.open(`wallet:${address}`)}
              />
            </>
          }
          hint={[
            when(w.at),
            w.cohort ? code(w.cohort) : "",
            w.prior_closed ? `${w.prior_closed} Positionen davor` : "",
          ]
            .filter(Boolean)
            .join(" · ")}
          value={`${sol(w.lamports, 3)} SOL`}
        />
      ))}
      {c ? <ConsensusFacts row={row} /> : null}
    </Box>
  );
}

function ConsensusFacts({ row }: { row: SignalRow }) {
  const c = row.consensus;
  if (!c) return null;
  return (
    <>
      <Metric
        label="Unabhängige Stimmen (vermutet)"
        value={`${num(c.voices)} aus ${num(c.wallets)} Wallets`}
      />
      <Metric
        label="Hinweise auf Zusammenhang"
        value={
          c.dependence.length
            ? c.dependence.map(code).join(", ")
            : "keine gefunden"
        }
      />
      <Metric label="Nettozufluss" value={`${signed(c.net)} SOL`} />
      <Metric label="Größter Anteil" value={share(c.top_share)} />
      <Metric
        label="Danach in 120 s"
        value={
          row.after
            ? `${num(row.after.further_buyers_120)} weitere Käufer, ${num(row.after.members_sold_120)} Beteiligte verkauften`
            : "–"
        }
        hint={row.after?.complete ? undefined : "unvollständig beobachtet"}
      />
    </>
  );
}

// --- consensus events ----------------------------------------------------------------------------

export function ConsensusView({ nav }: { nav: Navigation }) {
  const { found, offset } = useSignals(nav, "B3_60", "all", 10);
  return (
    <Kept polled={found} what="Konsens-Ereignisse">
      {(data) => (
        <>
          <p className="sr-muted">
            Mindestens drei vermutlich unabhängige Käufer in 60 s. Fehlende
            Hinweise belegen keine Unabhängigkeit.
          </p>
          {data.rows.length === 0 ? (
            <div className="sr-empty">
              Kein Konsens-Ereignis für diese Einstellungen.
            </div>
          ) : null}
          {data.rows.map((r) => (
            <Box
              key={r.key}
              title={
                <button
                  type="button"
                  className="sr-link"
                  onClick={() => nav.open(`signal:${r.key}`)}
                >
                  {when(r.signal_at)} · {r.mint.slice(0, 4)}…{r.mint.slice(-4)}
                </button>
              }
              aside={
                <span className="sr-badge">
                  {data.reasons[r.reason] ?? r.reason}
                </span>
              }
            >
              <ol className="sr-order">
                {r.wallets.map((w, index) => (
                  <li key={`${w.address}-${index}`}>
                    <WalletButton
                      address={w.address}
                      onOpen={(address) => nav.open(`wallet:${address}`)}
                    />{" "}
                    <small>
                      {sol(w.lamports, 3)} SOL
                      {w.cohort ? ` · ${code(w.cohort)}` : ""}
                    </small>
                  </li>
                ))}
              </ol>
              <ConsensusFacts row={r} />
              <Metric label="Liquidität" value={`${sol(r.liquidity, 2)} SOL`} />
              <Metric
                label="Netto SOL"
                value={<Money value={r.net} digits={5} />}
              />
            </Box>
          ))}
          <Pager
            offset={offset}
            limit={10}
            total={data.total}
            onChange={(next) => nav.set({ seite: next ? String(next) : "" })}
          />
        </>
      )}
    </Kept>
  );
}
