"use client";
import { duration, num, when } from "@/lib/cockpit";
import {
  code,
  researchPath,
  share,
  signed,
  signedShare,
  sol,
  type Filters,
  type Summary,
  type Short,
  type WalletRows,
  type WalletView,
} from "@/lib/strategy";
import { useRead } from "../shell";
import type { Navigation } from "./area";
import {
  Box,
  Kept,
  Metric,
  Money,
  Pager,
  TokenButton,
  WalletButton,
  WalletProfileLink,
} from "./parts";

const PAGE = 25;

export function WalletsView({ nav }: { nav: Navigation }) {
  const offset = Number(nav.extra("seite")) || 0;
  const found = useRead<WalletRows>(
    researchPath("wallets", nav.filters, {
      offset: String(offset),
      limit: String(PAGE),
    }),
  );
  return (
    <Kept polled={found} what="Nachahmung je Wallet">
      {(data) => (
        <Box title={`${num(data.total)} Wallets mit Kaufsignalen`}>
          <p>
            Vollständige Kopie von Käufen und Verkäufen, je Wallet ein eigenes
            Buch. Die Tabelle beginnt mit den meisten bewerteten Positionen.
          </p>
          <div
            className="sr-scroll"
            tabIndex={0}
            aria-label="Nachahmung je Wallet"
          >
            <table>
              <caption className="ck-sr">Ergebnis je verfolgter Wallet</caption>
              <thead>
                <tr>
                  <th scope="col">Wallet</th>
                  <th scope="col">Bewertet</th>
                  <th scope="col">Netto SOL</th>
                  <th scope="col">ROI</th>
                  <th scope="col">Wallet selbst¹</th>
                  <th scope="col">Treffer</th>
                  <th scope="col">Token</th>
                  <th scope="col">Beleg</th>
                </tr>
              </thead>
              <tbody>
                {data.rows.map((r) => (
                  <tr key={r.address}>
                    <th scope="row">
                      <WalletButton
                        address={r.address}
                        onOpen={(address) => nav.open(`wallet:${address}`)}
                      />
                    </th>
                    <td>
                      {num(r.positions)} / {num(r.signals)}
                    </td>
                    <td>
                      <Money value={r.net} />
                    </td>
                    <td>{signedShare(r.roi)}</td>
                    <td>{signedShare(r.wallet_roi_same)}</td>
                    <td>{share(r.hit_rate)}</td>
                    <td>{num(r.tokens)}</td>
                    <td>{code(r.evidence)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="sr-muted">
            ¹ Rendite der Wallet auf denselben Positionen, ohne Zeitversatz.
          </p>
          <Pager
            offset={offset}
            limit={PAGE}
            total={data.total}
            onChange={(next) => nav.set({ seite: next ? String(next) : "" })}
          />
        </Box>
      )}
    </Kept>
  );
}

// One wallet: what it reached, what a follower could have reached. Used in the
// side panel here and in the wallet detail of Wallet Intelligence.
export function WalletResearch({
  address,
  filters,
  nav,
}: {
  address: string;
  filters: Filters;
  nav?: Navigation;
}) {
  const found = useRead<WalletView>(researchPath(`wallet/${address}`, filters));
  return (
    <Kept polled={found} what="Strategieforschung zur Wallet">
      {(data) =>
        data.signals === 0 ? (
          <div className="sr-empty">
            Kein auswertbares Kaufsignal dieser Wallet in den marktweiten
            Aufzeichnungen. Nachgeladene Einzeltransaktionen lösen keine Signale
            aus.
          </div>
        ) : (
          <>
            {nav ? (
              <Box title={<span className="sr-mono sr-break">{address}</span>}>
                <WalletProfileLink address={address} back={nav.href} />
              </Box>
            ) : null}
            <DelayTable
              title="Hypothetisch erreichbar, Sicherheit belegt"
              rows={data.bases.proven}
            />
            <DelayTable
              title="Theoretische Obergrenze, Sicherheit unbekannt zugelassen"
              rows={data.bases.theoretical}
            />
            <Box title="Einstiegsmuster">
              <Metric label="Kaufsignale" value={num(data.signals)} />
              <Counts label="Marktphase" values={data.entries.market_phase} />
              <Counts label="Tokenalter" values={data.entries.token_age} />
              <Counts label="Liquidität" values={data.entries.liquidity} />
              <Metric
                label="Kursänderung in den 60 s davor, Median"
                value={signedShare(data.entries.return_60_median)}
              />
            </Box>
            <Box title="Ausstiegsverhalten">
              <Metric
                label="Haltedauer, Median"
                value={duration(data.exits.hold_median)}
              />
              <Metric
                label="Verkauf in mehreren Schritten"
                value={num(data.exits.staged_sales)}
              />
              <Metric label="Nachkäufe" value={num(data.exits.added_buys)} />
              <Metric
                label="Wiedereinstiege"
                value={num(data.exits.reentries)}
              />
              <Metric
                label="Noch offen oder Verkauf nicht gesehen"
                value={num(data.exits.still_open)}
              />
            </Box>
            <Box
              title={`Konsens-Beteiligung (${data.consensus.length === 20 ? "letzte 20" : data.consensus.length})`}
            >
              {data.consensus.length === 0 ? (
                <p>Keine Beteiligung an einem Konsens-Ereignis.</p>
              ) : (
                data.consensus.slice(0, 8).map((c) => (
                  <Metric
                    key={c.key}
                    label={
                      nav ? (
                        <button
                          type="button"
                          className="sr-link"
                          onClick={() => nav.open(`signal:${c.key}`)}
                        >
                          {when(c.at)}
                        </button>
                      ) : (
                        when(c.at)
                      )
                    }
                    hint={`${c.mint.slice(0, 4)}…${c.mint.slice(-4)}`}
                    value={`${num(c.voices)} Stimmen, ${num(c.wallets)} Wallets`}
                  />
                ))
              )}
            </Box>
            <Box title="Beispiele">
              {data.examples.map((e) => (
                <Metric
                  key={e.key}
                  label={
                    nav ? (
                      <button
                        type="button"
                        className="sr-link"
                        onClick={() => nav.open(`signal:${e.key}`)}
                      >
                        {when(e.at)}
                      </button>
                    ) : (
                      when(e.at)
                    )
                  }
                  hint={`${code(e.market_phase)} · Sicherheit ${code(e.security)}`}
                  value={
                    e.wallet?.net === null || e.wallet?.net === undefined
                      ? "offen"
                      : `${signed(e.wallet.net)} SOL`
                  }
                />
              ))}
              {nav && data.examples[0] ? (
                <p>
                  Alle Signale im jüngsten Token:{" "}
                  <TokenButton
                    mint={data.examples[0].mint}
                    onOpen={(mint) => nav.open("signals:A1", { token: mint })}
                  />
                </p>
              ) : null}
            </Box>
          </>
        )
      }
    </Kept>
  );
}

function Counts({
  label,
  values,
}: {
  label: string;
  values: Record<string, number>;
}) {
  return (
    <Metric
      label={label}
      value={Object.entries(values)
        .sort((a, b) => b[1] - a[1])
        .map(([key, count]) => `${code(key)} ${num(count)}`)
        .join(", ")}
    />
  );
}

function DelayTable({
  title,
  rows,
}: {
  title: string;
  rows: (Summary & { delay: number; same: Short })[];
}) {
  return (
    <Box title={title}>
      <div className="sr-scroll" tabIndex={0} aria-label={title}>
        <table>
          <caption className="ck-sr">{title}</caption>
          <thead>
            <tr>
              <th scope="col">Versatz</th>
              <th scope="col">Bewertet</th>
              <th scope="col">Brutto</th>
              <th scope="col">Kosten</th>
              <th scope="col">Netto SOL</th>
              <th scope="col">Treffer</th>
              <th scope="col">Identische Fälle</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const f = r.figures;
              return (
                <tr key={r.delay}>
                  <th scope="row">{r.delay} s</th>
                  <td>
                    {num(f.positions)} / {num(r.signals)}
                  </td>
                  <td>{signed(f.gross)}</td>
                  <td>
                    {f.gross === undefined || f.net === undefined
                      ? "–"
                      : sol(f.gross - f.net)}
                  </td>
                  <td>
                    <Money value={f.net} />
                  </td>
                  <td>{share(f.hit_rate)}</td>
                  <td>
                    <Money value={r.same.net} />{" "}
                    <small>({num(r.same.positions)})</small>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Box>
  );
}
