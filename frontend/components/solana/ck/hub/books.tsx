"use client";
import { useState } from "react";
import Link from "next/link";
import { num } from "@/lib/cockpit";
import { share, sol } from "@/lib/strategy";
import { signalsHref } from "@/lib/signals";
import { awayText, type Hub, type StrategyRow } from "@/lib/intelligence";
import { Box, Money, Segments } from "../strategy/parts";
import { StrategyMark } from "../signals/parts";

const SAMPLES = [
  ["secure", "Sicherheit belegt"],
  ["research", "Alle Kandidaten"],
] as const;
type Sample = (typeof SAMPLES)[number][0];

// Five books side by side. There is deliberately no total: the strategies bet on the
// same tokens, so a sum would count one course several times.
export function Books({ part }: { part: Hub["strategies"] }) {
  const [sample, setSample] = useState<Sample>("secure");
  if (!part.available)
    return (
      <Box title="Strategien im Vergleich">
        <p className="sr-muted" role="status">
          {awayText(part.reason)}
        </p>
      </Box>
    );
  return (
    <Box
      title="Strategien im Vergleich"
      aside={
        <Segments
          label="Stichprobe"
          options={SAMPLES}
          value={sample}
          onChange={setSample}
        />
      }
    >
      <div className="ck-table-wrap ck-stacked">
        <table className="hb-books">
          <thead>
            <tr>
              <th scope="col">Strategie</th>
              <th scope="col" className="ck-num">
                Kandidaten
              </th>
              <th scope="col" className="ck-num">
                Qualifiziert
              </th>
              <th scope="col" className="ck-num">
                Abgeschlossen
              </th>
              <th scope="col" className="ck-num">
                Offen
              </th>
              <th scope="col" className="ck-num">
                Unaufgelöst
              </th>
              <th scope="col" className="ck-num">
                Netto, SOL
              </th>
              <th scope="col" className="ck-num">
                Je Position
              </th>
              <th scope="col" className="ck-num">
                Trefferquote
              </th>
              <th scope="col">Vorwärtsprüfung</th>
            </tr>
          </thead>
          <tbody>
            {part.items.map((row) => (
              <BookRow key={row.key} row={row} sample={sample} />
            ))}
          </tbody>
        </table>
      </div>
      <p className="sr-muted">
        Hypothetische Simulationen nach Kosten, kein erwirtschafteter Gewinn.
        Jede Strategie steht für sich, eine Summe gibt es nicht. Musterfall:{" "}
        {num(Number(part.case.delay))} s Verzögerung,{" "}
        {sol(Number(part.case.size), 2)} SOL, Ausstieg nach{" "}
        {String(part.case.exit)}.
      </p>
    </Box>
  );
}

function BookRow({ row, sample }: { row: StrategyRow; sample: Sample }) {
  const book = row.books[sample];
  const met = row.progress.forward.filter((item) => item.met).length;
  return (
    <tr>
      <td data-label="Strategie">
        <Link
          className="si-strategy"
          href={`/solana/strategy-research?strategie=${row.key}#strategien`}
        >
          <StrategyMark id={row.key} /> <span>{row.name}</span>
        </Link>
      </td>
      <td data-label="Kandidaten" className="ck-num">
        <Link href={signalsHref({ strategy: row.key })}>
          {num(book?.candidates)}
        </Link>
      </td>
      <td data-label="Qualifiziert" className="ck-num">
        {num(row.counts.qualified)}
      </td>
      <td data-label="Abgeschlossen" className="ck-num">
        {num(book?.closed ?? 0)}
      </td>
      <td data-label="Offen" className="ck-num">
        {num(book?.pending ?? 0)}
      </td>
      <td data-label="Unaufgelöst" className="ck-num">
        {num(book?.unresolved ?? 0)}{" "}
        <small>{share(book?.unresolved_share, 0)}</small>
      </td>
      <td data-label="Netto, SOL" className="ck-num">
        <Money value={book?.net} digits={4} />
      </td>
      <td data-label="Je Position" className="ck-num">
        <Money value={book?.mean} digits={4} />
      </td>
      <td data-label="Trefferquote" className="ck-num">
        {share(book?.hit_rate, 0)}
      </td>
      <td data-label="Vorwärtsprüfung">
        {row.stage_name ?? "nicht begonnen"}
        <small>
          {num(row.forward_positions)} Positionen, {met} von{" "}
          {row.progress.forward.length} Kriterien
        </small>
      </td>
    </tr>
  );
}
